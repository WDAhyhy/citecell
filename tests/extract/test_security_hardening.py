"""Opus 安全审查回归测试（Issues #3d / #4 / #5 / #6）。

覆盖：
1. Issue #4：控制字符与 XML 非法字符（``\\x00``–``\\x1f`` 除 ``\\t\\n\\r``，及 ``\\ufffe``/``\\uffff``）
   在 ``write_xlsx`` / ``write_csv`` / ``cli.main`` 中不崩溃、不泄露机密正文。
2. Issue #4 顺序不变量：先剥离 XML 非法字符，再做 ``guard_cell`` 公式前缀防护，
   防止 ``"\\x07=1+1"`` / ``"\\x00+SUM(A1)"`` / ``"\\n=1+1"`` 绕过公式注入防护，且保持幂等。
3. Issue #5：``--run-id`` 正则白名单校验与防覆盖保护（拒绝路径穿越、绝对路径、超长、已存在目录，
   且在调用模型后端前失败）。
4. Issue #3：批处理单文档异常隔离（解析器抛出意外 ``RuntimeError`` 等异常时不中断整批，
   机密异常消息不进入日志、清单或结果）。
5. Issue #3 CLI 脱敏：``ValidationError`` 与未预期 ``Exception`` 不向 stderr/stdout 泄露输入值或机密文本。
6. Issue #6 对齐：``LLMCandidateProducer`` 记录的 ``Attempt.request_sha256`` 与 ``CachedBackend.key_for`` 对齐。
"""

from __future__ import annotations

import asyncio
import csv
import hashlib
import json
import logging
import re
import shutil
from datetime import datetime, timezone
from pathlib import Path

import pytest
from openpyxl import load_workbook

from citecell.backends import (
    CachedBackend,
    FakeBackend,
    FileResponseCache,
    OpenAICompatibleBackend,
)
from citecell.canonical import canonical_json
from citecell.cli import main
from citecell.export import (
    correction_table,
    evidence_table,
    guard_cell,
    values_table,
    write_csv,
    write_xlsx,
)
from citecell.extract import CiteCellPipeline, build_pipeline
from citecell.extract.producer import LLMCandidateProducer
from citecell.manifest import build_manifest
from citecell.models import (
    ChatRequest,
    ChatResponse,
    Correction,
    DocFormat,
    DocumentResult,
    Evidence,
    ExtractionRecord,
    Issue,
    IssueCode,
    KeySet,
    KeySpec,
    LocatorPrecision,
    MatchLevel,
    ReviewAction,
    RunConfig,
    RunResult,
    Severity,
    Status,
    TextValue,
    UsageStats,
    ValueType,
    XlsxLocator,
)
from citecell.prompting import DefaultContextPlanner, PromptRendererV1
from citecell.verify import SimpleMerger, Verifier as CoreVerifier

ILLEGAL_XML_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")
FORMULA_CHARS = set("=+-@＝＋－＠")
LEADING_STRIP = "​‌‍⁠﻿　  \t\r\n"


# ---------------------------------------------------------------------------
# 1. Issue #4：控制字符在导出与 CLI 中不崩溃、不泄露机密文本
# ---------------------------------------------------------------------------


def test_control_chars_in_records_export_xlsx_and_csv_cleanly(make_docx, tmp_path: Path) -> None:
    path = make_docx()
    backend = FakeBackend(["unused"], repeat_last=True)
    config = RunConfig(backend=backend.info(), max_semantic_retries=0)
    base = asyncio.run(build_pipeline(backend, config).run([path], KeySet(name="ks", keys=[KeySpec(key="合同编号")]), config, run_id="ctrl"))

    secret_ctrl = "机密正文片段\x00A\x07B\x0bC\x0cD\x1fE\ufffeF\uffffy"
    multiline_safe = "第一行\n第二行\t列值"
    doc_id = base.documents[0].info.doc_id
    info = base.documents[0].info.model_copy(update={"display_name": f"doc\x07name.docx"})

    ev = Evidence(
        doc_id=doc_id,
        block_id="para2",
        claimed_block_id="para1\x07",
        quote=secret_ctrl,
        match_level=MatchLevel.EXACT,
        char_start=0,
        char_end=len(secret_ctrl),
        locator=XlsxLocator(
            sheet_index=0,
            sheet_name="表\x07一",
            cell="B2",
            row_number=2,
            column_number=2,
        ),
        precision=LocatorPrecision.CHAR,
    )
    rec_review = ExtractionRecord(
        doc_id=doc_id,
        key="合同编号",
        status=Status.NEEDS_REVIEW,
        value=None,
        value_text=secret_ctrl,
        evidence=[ev],
        issues=[Issue(code=IssueCode.QUOTE_NOT_IN_BLOCK, severity=Severity.WARNING, message="引文未命中")],
    )
    rec_text = ExtractionRecord(
        doc_id=doc_id,
        key="备注",
        status=Status.NEEDS_REVIEW,
        value=TextValue(text=secret_ctrl + "\n" + multiline_safe),
        value_text=secret_ctrl,
        issues=[Issue(code=IssueCode.POSSIBLE_MISS, severity=Severity.WARNING, message="待核")],
    )
    ks = KeySet(
        name="ks",
        keys=[
            KeySpec(key="合同编号", value_type=ValueType.TEXT),
            KeySpec(key="备注", value_type=ValueType.TEXT),
        ],
    )
    result = RunResult(manifest=base.manifest, documents=[DocumentResult(info=info, records=[rec_review, rec_text])])
    corrections = {
        (doc_id, "合同编号"): Correction(
            correction_id="c1",
            run_id="ctrl",
            doc_id=doc_id,
            key="合同编号",
            action=ReviewAction.CORRECT,
            value_text=secret_ctrl,
            reviewer="rev\x07",
            created_at=datetime(2026, 11, 30, tzinfo=timezone.utc),
            note=f"修正说明：{secret_ctrl}",
        )
    }

    xlsx_path = tmp_path / "results.xlsx"
    val_csv = tmp_path / "values.csv"
    ev_csv = tmp_path / "evidence.csv"
    corr_csv = tmp_path / "corrections.csv"

    write_xlsx(result, ks, xlsx_path, corrections=corrections)
    write_csv(values_table(result, ks), val_csv)
    write_csv(evidence_table(result), ev_csv)
    write_csv(correction_table(corrections), corr_csv)

    wb = load_workbook(xlsx_path)
    assert wb.sheetnames == ["值", "证据", "人工修正"]
    for ws in wb.worksheets:
        for row in ws.iter_rows():
            for cell in row:
                if isinstance(cell.value, str):
                    assert not ILLEGAL_XML_RE.search(cell.value), (ws.title, cell.coordinate, repr(cell.value))

    # 确认合法的多行/制表符内容保留，且非法字符已去除后正文本身仍在工作表中可读。
    assert wb["值"]["B2"].value == "【待复核】机密正文片段ABCDEFy"
    assert "第一行\n第二行\t列值" in wb["值"]["C2"].value

    for csv_path in (val_csv, ev_csv, corr_csv):
        with csv_path.open(encoding="utf-8-sig", newline="") as fh:
            for row in csv.reader(fh):
                for cell in row:
                    assert not ILLEGAL_XML_RE.search(cell), (csv_path.name, repr(cell))


def test_cli_extract_with_control_char_in_needs_review_succeeds_without_leaking(
    make_docx, parse, keyset_one, tmp_path: Path, capsys
) -> None:
    doc_path = make_docx("secret.docx")
    parsed_doc = parse(doc_path)
    ks_path = tmp_path / "keyset.json"
    ks_path.write_text(keyset_one.model_dump_json(), encoding="utf-8")

    # 预先写入响应缓存，使 CLI 在 --replay-only 下复现模型返回含 \u0007 的待复核文本。
    cache_dir = tmp_path / "cache"
    inner = OpenAICompatibleBackend(
        base_url="http://127.0.0.1:9/v1",
        model="test-model",
        max_concurrency=2,
        max_transport_retries=0,
    )
    cached = CachedBackend(inner, FileResponseCache(cache_dir))
    config = RunConfig(backend=inner.info(), max_semantic_retries=0, replay_only=True)
    planner = DefaultContextPlanner()
    renderer = PromptRendererV1()
    win = planner.plan(parsed_doc, keyset_one.keys, budget_tokens=config.context_budget_tokens, config=config)[0]
    bundle = renderer.render_extraction(parsed_doc, win, keyset_one.keys, config)
    req = ChatRequest(
        messages=bundle.messages,
        json_schema=bundle.output_schema,
        temperature=config.backend.temperature,
        top_p=config.backend.top_p,
        seed=config.backend.seed,
        max_tokens=config.backend.max_tokens,
        timeout_s=config.backend.timeout_s,
    )
    llm_json = json.dumps(
        {
            "fields": [
                {
                    "key": "合同编号",
                    "evidence": [{"block_id": win.block_ids[0], "quote": "机密正文片段\u0007y"}],
                    "value": "机密正文片段\u0007y",
                }
            ]
        },
        ensure_ascii=False,
    )
    cached.cache.put(cached.key_for(req), ChatResponse(content=llm_json))

    out_root = tmp_path / "runs"
    code = main(
        [
            "extract",
            str(doc_path),
            "--keyset",
            str(ks_path),
            "--base-url",
            "http://127.0.0.1:9/v1",
            "--model",
            "test-model",
            "--max-transport-retries",
            "0",
            "--max-semantic-retries",
            "0",
            "--cache-dir",
            str(cache_dir),
            "--replay-only",
            "--out",
            str(out_root),
            "--run-id",
            "ctrl-cli",
        ]
    )
    io = capsys.readouterr()
    assert "机密正文片段" not in io.out
    assert "机密正文片段" not in io.err
    assert code == 0
    wb = load_workbook(out_root / "ctrl-cli" / "results.xlsx")
    assert wb["值"]["B2"].value == "【待复核】机密正文片段y"


# ---------------------------------------------------------------------------
# 2. Issue #4 顺序不变量：控制字符剥离先于公式注入防护，且保持幂等
# ---------------------------------------------------------------------------


BYPASS_PAYLOADS = [
    "\x07=1+1",
    "\x00+SUM(A1)",
    "\x1f-1+1",
    "\ufffe@SUM(1)",
    "\x0b\u200b=1+1",
    "\x0c\t=1+1",
    "\n=1+1",
    " \n=1+1",
    "\x07\n=HYPERLINK(\"http://evil\",\"x\")",
]


@pytest.mark.parametrize("payload", BYPASS_PAYLOADS)
def test_control_char_formula_bypass_is_blocked_and_idempotent(make_docx, payload: str, tmp_path: Path) -> None:
    guarded = guard_cell(payload)
    assert not ILLEGAL_XML_RE.search(guarded), repr(guarded)
    assert guarded[:1] not in ("\t", "\r", "\n"), repr(guarded)
    assert guarded.lstrip(LEADING_STRIP)[:1] not in FORMULA_CHARS, repr(guarded)
    # 幂等性：再次防护不得产生双单引号或改变结果。
    assert guard_cell(guarded) == guarded, repr(payload)
    assert not guarded.startswith("''"), repr(guarded)

    # 写入 CSV 与 XLSX 后读回校验。
    csv_path = tmp_path / "bypass.csv"
    write_csv([["列"], [payload]], csv_path)
    with csv_path.open(encoding="utf-8-sig", newline="") as fh:
        rows = list(csv.reader(fh))
    cell_csv = rows[1][0]
    assert not ILLEGAL_XML_RE.search(cell_csv)
    assert cell_csv[:1] not in ("\t", "\r", "\n")
    assert cell_csv.lstrip(LEADING_STRIP)[:1] not in FORMULA_CHARS

    path = make_docx()
    backend = FakeBackend(["unused"], repeat_last=True)
    config = RunConfig(backend=backend.info(), max_semantic_retries=0)
    ks = KeySet(name="ks", keys=[KeySpec(key="合同编号")])
    base = asyncio.run(build_pipeline(backend, config).run([path], ks, config, run_id="byp"))
    doc_id = base.documents[0].info.doc_id
    rec = ExtractionRecord(
        doc_id=doc_id,
        key="合同编号",
        status=Status.NEEDS_REVIEW,
        value=TextValue(text=payload),
        value_text=payload,
        issues=[Issue(code=IssueCode.VALUE_UNPARSEABLE, severity=Severity.WARNING, message="x")],
    )
    # values 表中 needs_review 带 "【待复核】" 前缀，evidence 表的「值」列直接是 format_value(rec.value) = payload！
    result = RunResult(manifest=base.manifest, documents=[DocumentResult(info=base.documents[0].info, records=[rec])])
    xlsx_path = tmp_path / "bypass.xlsx"
    write_xlsx(result, ks, xlsx_path)
    wb = load_workbook(xlsx_path)
    ev_val = wb["证据"]["D2"].value
    assert isinstance(ev_val, str)
    assert not ILLEGAL_XML_RE.search(ev_val)
    assert ev_val[:1] not in ("\t", "\r", "\n")
    assert ev_val.lstrip(LEADING_STRIP)[:1] not in FORMULA_CHARS


# ---------------------------------------------------------------------------
# 3. Issue #5：--run-id 路径穿越与覆盖防护
# ---------------------------------------------------------------------------


INVALID_RUN_IDS = [
    "../../ESCAPED",
    "/tmp/citecell_abs_escape_test",
    ".",
    "-bad",
    "a" * 65,
    "a/b",
    "a\\b",
]


@pytest.mark.parametrize("bad_run_id", INVALID_RUN_IDS)
def test_cli_rejects_invalid_run_id_before_backend_and_without_escaping_out(
    make_docx, keyset_one, bad_run_id: str, tmp_path: Path, monkeypatch
) -> None:
    doc_path = make_docx()
    ks_path = tmp_path / "keyset.json"
    ks_path.write_text(keyset_one.model_dump_json(), encoding="utf-8")

    # out 放在嵌套子目录下，便于检测 ../../ESCAPED 是否写到了父级目录。
    sandbox = tmp_path / "nest1" / "nest2"
    sandbox.mkdir(parents=True)
    out_root = sandbox / "runs"

    backend_called = False

    async def _forbidden_chat(self, request):  # noqa: ANN001, ARG001
        nonlocal backend_called
        backend_called = True
        raise AssertionError("非法 --run-id 不应触发后端调用")

    monkeypatch.setattr(OpenAICompatibleBackend, "chat", _forbidden_chat)

    abs_target = Path("/tmp/citecell_abs_escape_test")
    try:
        code = main(
            [
                "extract",
                str(doc_path),
                "--keyset",
                str(ks_path),
                "--base-url",
                "http://127.0.0.1:9/v1",
                "--model",
                "test-model",
                "--no-cache",
                "--out",
                str(out_root),
                f"--run-id={bad_run_id}",
            ]
        )
        assert code != 0
        assert not backend_called, f"run_id={bad_run_id!r} 触发了后端调用"
        assert not (tmp_path / "nest1" / "ESCAPED").exists()
        assert not abs_target.exists()
        if out_root.exists():
            assert list(out_root.iterdir()) == []
    finally:
        if abs_target.exists():
            shutil.rmtree(abs_target, ignore_errors=True)


def test_cli_refuses_to_overwrite_existing_run_id(
    make_docx, keyset_one, tmp_path: Path, monkeypatch
) -> None:
    doc_path = make_docx()
    ks_path = tmp_path / "keyset.json"
    ks_path.write_text(keyset_one.model_dump_json(), encoding="utf-8")
    out_root = tmp_path / "runs"

    code1 = main(
        [
            "extract",
            str(doc_path),
            "--keyset",
            str(ks_path),
            "--base-url",
            "http://127.0.0.1:9/v1",
            "--model",
            "test-model",
            "--max-transport-retries",
            "0",
            "--no-cache",
            "--out",
            str(out_root),
            "--run-id",
            "keep-me-1",
        ]
    )
    assert code1 == 0
    manifest_path = out_root / "keep-me-1" / "manifest.json"
    original_bytes = manifest_path.read_bytes()

    backend_called = False

    async def _forbidden_chat(self, request):  # noqa: ANN001, ARG001
        nonlocal backend_called
        backend_called = True
        raise AssertionError("重复 --run-id 不应触发后端调用")

    monkeypatch.setattr(OpenAICompatibleBackend, "chat", _forbidden_chat)

    code2 = main(
        [
            "extract",
            str(doc_path),
            "--keyset",
            str(ks_path),
            "--base-url",
            "http://127.0.0.1:9/v1",
            "--model",
            "test-model",
            "--max-transport-retries",
            "0",
            "--no-cache",
            "--out",
            str(out_root),
            "--run-id",
            "keep-me-1",
        ]
    )
    assert code2 != 0
    assert not backend_called
    assert manifest_path.read_bytes() == original_bytes


@pytest.mark.parametrize("bad_run_id", ["../../ESCAPED", "/tmp/abs", ".", "-bad", "a" * 65, "a/b", "a\\b", ""])
def test_pipeline_and_manifest_validate_run_id(make_docx, keyset_one, bad_run_id: str) -> None:
    path = make_docx()
    backend = FakeBackend(["unused"], repeat_last=True)
    config = RunConfig(backend=backend.info())

    with pytest.raises(ValueError, match="run_id"):
        asyncio.run(build_pipeline(backend, config).run([path], keyset_one, config, run_id=bad_run_id))

    with pytest.raises(ValueError, match="run_id"):
        build_manifest(
            run_id=bad_run_id,
            created_at=datetime(2026, 11, 30, tzinfo=timezone.utc),
            finished_at=None,
            config=config,
            keyset=keyset_one,
            documents=[],
            components=[],
            template_id="v1",
            template_sha256="0" * 64,
            output_schema={},
            dependencies={},
            usage=UsageStats(),
        )


# ---------------------------------------------------------------------------
# 4. Issue #3：单文档解析异常隔离，不中断整批，且不泄露异常消息
# ---------------------------------------------------------------------------


def test_pipeline_isolates_unexpected_parser_exception_without_leaking_text(
    make_docx, parse, block_id_of, keyset_one, caplog
) -> None:
    doc1 = make_docx("doc1.docx", paragraphs=("损坏触发文档",))
    doc2 = make_docx("doc2.docx")
    parsed2 = parse(doc2)
    bid2 = block_id_of(parsed2, "HT-2024-001")

    class _ExplodingParser:
        name = "exploding"
        version = "1"
        formats = frozenset({DocFormat.DOCX})

        def parse(self, path: Path, *, display_name: str | None = None):  # noqa: ANN001, ANN202
            raise RuntimeError("机密正文路径/secret_body_snippet")

    from citecell.parsing import build_default_registry

    default_reg = build_default_registry()

    class _MixedRegistry:
        def for_path(self, path: Path):  # noqa: ANN202
            if Path(path) == doc1:
                return _ExplodingParser()
            return default_reg.for_path(path)

    llm_ok = json.dumps(
        {
            "fields": [
                {
                    "key": "合同编号",
                    "evidence": [{"block_id": bid2, "quote": "HT-2024-001"}],
                    "value": "HT-2024-001",
                }
            ]
        },
        ensure_ascii=False,
    )
    backend = FakeBackend([llm_ok], repeat_last=True)
    config = RunConfig(backend=backend.info(), max_semantic_retries=0)
    planner = DefaultContextPlanner()
    renderer = PromptRendererV1()
    verifier = CoreVerifier()
    producer = LLMCandidateProducer(backend=backend, renderer=renderer, planner=planner, verifier=verifier)
    pipeline = CiteCellPipeline(
        registry=_MixedRegistry(),
        producers=[producer],
        verifier=verifier,
        resolver=SimpleMerger(),
        renderer=renderer,
        planner=planner,
    )

    caplog.set_level(logging.DEBUG, logger="citecell")
    result = asyncio.run(pipeline.run([doc1, doc2], keyset_one, config, run_id="batch-iso"))

    assert len(result.documents) == 2
    r1 = result.documents[0].records[0]
    r2 = result.documents[1].records[0]
    assert r1.status == Status.FAILED
    assert IssueCode.UNSUPPORTED_DOCUMENT in {i.code for i in r1.issues}
    assert r2.status == Status.GROUNDED
    assert r2.value_text == "HT-2024-001"

    combined = caplog.text + canonical_json(result.manifest) + canonical_json(result)
    assert "机密正文" not in combined
    assert "secret_body_snippet" not in combined


# ---------------------------------------------------------------------------
# 5. Issue #3 CLI 脱敏：ValidationError 与未预期异常不泄露输入值或机密文本
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "malformed_json",
    [
        '{"name": "SECRET_TOKEN_XYZ", "keys": []}',
        '{"name": "ks", "keys": [{"key": "   SECRET_TOKEN_XYZ   "}]}',
        '{"SECRET_TOKEN_XYZ": "confidential", "name": "ks", "keys": [{"key": "合同编号"}]}',
        "{invalid json SECRET_TOKEN_XYZ",
    ],
)
def test_cli_validation_error_does_not_echo_secret_input(
    make_docx, malformed_json: str, tmp_path: Path, capsys
) -> None:
    doc_path = make_docx()
    ks_path = tmp_path / "bad_keyset.json"
    ks_path.write_text(malformed_json, encoding="utf-8")

    code = main(
        [
            "extract",
            str(doc_path),
            "--keyset",
            str(ks_path),
            "--base-url",
            "http://127.0.0.1:9/v1",
            "--model",
            "test-model",
            "--no-cache",
            "--out",
            str(tmp_path / "runs"),
            "--run-id",
            "val-err",
        ]
    )
    io = capsys.readouterr()
    assert code == 2
    assert "SECRET_TOKEN_XYZ" not in io.err
    assert "SECRET_TOKEN_XYZ" not in io.out


def test_cli_unexpected_exception_returns_1_and_hides_message(
    make_docx, keyset_one, tmp_path: Path, monkeypatch, capsys
) -> None:
    doc_path = make_docx()
    ks_path = tmp_path / "keyset.json"
    ks_path.write_text(keyset_one.model_dump_json(), encoding="utf-8")

    import citecell.cli as cli_mod

    def _boom(*args, **kwargs):  # noqa: ANN002, ANN003
        raise RuntimeError("SECRET_TOKEN_XYZ 机密正文片段")

    monkeypatch.setattr(cli_mod, "build_pipeline", _boom)

    code = main(
        [
            "extract",
            str(doc_path),
            "--keyset",
            str(ks_path),
            "--base-url",
            "http://127.0.0.1:9/v1",
            "--model",
            "test-model",
            "--no-cache",
            "--out",
            str(tmp_path / "runs"),
            "--run-id",
            "boom-run",
        ]
    )
    io = capsys.readouterr()
    assert code == 1
    assert "内部错误（RuntimeError）" in io.err
    assert "SECRET_TOKEN_XYZ" not in io.err
    assert "SECRET_TOKEN_XYZ" not in io.out
    assert "机密正文" not in io.err


# ---------------------------------------------------------------------------
# 6. Issue #6 对齐：producer.py 的 Attempt.request_sha256 与 backend.key_for 对齐
# ---------------------------------------------------------------------------


def test_producer_attempt_request_sha256_matches_backend_key_for(
    make_docx, parse, block_id_of, keyset_one, tmp_path: Path
) -> None:
    path = make_docx()
    doc = parse(path)
    bid = block_id_of(doc, "HT-2024-001")
    content = json.dumps(
        {"fields": [{"key": "合同编号", "evidence": [{"block_id": bid, "quote": "HT-2024-001"}], "value": "HT-2024-001"}]},
        ensure_ascii=False,
    )
    inner = FakeBackend([content], repeat_last=True)

    # 1. 未包缓存时，Attempt.request_sha256 与 CachedBackend.key_for 完全一致（含 BackendInfo）。
    config = RunConfig(backend=inner.info(), max_semantic_retries=0)
    res_plain = asyncio.run(build_pipeline(inner, config).run([path], keyset_one, config, run_id="hash-plain"))
    cached = CachedBackend(inner, FileResponseCache(tmp_path / "cache"))
    assert res_plain.documents[0].attempts[0].request_sha256 == cached.key_for(inner.requests[0])

    # 2. 自定义 key_for 的包装后端：Attempt.request_sha256 优先使用 key_for。
    class _CustomKeyBackend:
        backend_id = inner.backend_id

        def info(self):  # noqa: ANN202
            return inner.info()

        def key_for(self, request: ChatRequest) -> str:
            return hashlib.sha256(("custom-backend-info|" + canonical_json(request.messages)).encode("utf-8")).hexdigest()

        async def chat(self, request: ChatRequest) -> ChatResponse:
            return await inner.chat(request)

    backend = _CustomKeyBackend()
    result = asyncio.run(build_pipeline(backend, config).run([path], keyset_one, config, run_id="hash-align"))
    attempt = result.documents[0].attempts[0]
    expected_key = backend.key_for(inner.requests[-1])
    assert attempt.request_sha256 == expected_key
