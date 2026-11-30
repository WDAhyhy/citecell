"""命令行入口（T10）：``citecell extract`` / ``citecell synth`` / ``citecell eval``。

输出只包含计数、状态与输出文件位置，不打印文档正文、引文或提示词。
运行产物写入 ``<out>/<run_id>/``：manifest.json、results.json、results_values.csv、
results_evidence.csv、results.xlsx（以及可选的 results_corrections 表，见 xlsx 的"人工修正"工作表）。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
import uuid
from collections import Counter
from collections.abc import Sequence
from pathlib import Path

from pydantic import ValidationError

from citecell.backends import (
    DEFAULT_CACHE_ROOT,
    PROFILE_NAMES,
    CachedBackend,
    FileResponseCache,
    OpenAICompatibleBackend,
    get_profile,
)
from citecell.canonical import canonical_json
from citecell.export import (
    evidence_table,
    load_corrections,
    values_table,
    write_csv,
    write_results_json,
    write_xlsx,
)
from citecell.extract.pipeline import build_pipeline
from citecell.interfaces import BackendError, UnsupportedDocumentError
from citecell.manifest import validate_run_id
from citecell.models import (
    DifficultyConfig,
    DocFormat,
    GenerationConfig,
    KeySet,
    RunConfig,
    RunResult,
    Status,
)

DEFAULT_OUT_ROOT = Path("outputs/runs")
_DOC_SUFFIXES = {".pdf", ".docx", ".xlsx"}
logger = logging.getLogger("citecell.cli")


# ---------------------------------------------------------------- extract
def _cmd_extract(args: argparse.Namespace) -> int:
    run_id = validate_run_id(args.run_id) if args.run_id is not None else uuid.uuid4().hex[:16]
    out_root = Path(args.out)
    out_dir = out_root / run_id
    if out_dir.resolve().parent != out_root.resolve():
        raise ValueError("run_id 只能包含字母、数字、下划线与连字符（1–64 字符）")
    if out_dir.exists() or out_dir.is_symlink():
        raise FileExistsError("运行输出目录已存在，请指定新的 --run-id")

    keyset = KeySet.model_validate_json(Path(args.keyset).read_text(encoding="utf-8"))
    corrections = load_corrections(Path(args.corrections)) if args.corrections else None
    cache = None if args.no_cache else FileResponseCache(Path(args.cache_dir))
    inner = OpenAICompatibleBackend(
        base_url=args.base_url,
        model=args.model,
        allow_remote_backend=args.allow_remote_backend,
        max_concurrency=args.max_concurrency,
        max_transport_retries=args.max_transport_retries,
    )
    backend = CachedBackend(inner, cache, replay_only=args.replay_only) if cache is not None else inner
    info = backend.info()
    base = get_profile(args.profile, info) if args.profile else RunConfig(backend=info)

    overrides: dict[str, object] = {
        "record_filenames": args.record_filenames,
        "replay_only": args.replay_only,
        "allow_remote_backend": args.allow_remote_backend,
    }
    if args.max_semantic_retries is not None:
        overrides["max_semantic_retries"] = args.max_semantic_retries
    config = base.model_copy(update=overrides)

    pipeline = build_pipeline(backend, config)
    result: RunResult = asyncio.run(
        pipeline.run([Path(p) for p in args.paths], keyset, config, run_id=run_id)
    )

    out_root.mkdir(parents=True, exist_ok=True)
    out_dir.mkdir(parents=False, exist_ok=False)
    (out_dir / "manifest.json").write_text(canonical_json(result.manifest), encoding="utf-8")
    write_results_json(result, out_dir / "results.json")
    write_csv(values_table(result, keyset), out_dir / "results_values.csv")
    write_csv(evidence_table(result), out_dir / "results_evidence.csv")
    write_xlsx(result, keyset, out_dir / "results.xlsx", corrections=corrections)

    counts = Counter(r.status.value for d in result.documents for r in d.records)
    print(f"run_id: {run_id}")
    print(f"文档: {len(result.documents)}  键: {len(keyset.keys)}  尝试: {result.manifest.usage.total_attempts}")
    print("状态: " + ", ".join(f"{s.value}={counts.get(s.value, 0)}" for s in Status))
    print(f"输出: {out_dir}")
    return 0


# ---------------------------------------------------------------- synth
def _cmd_synth(args: argparse.Namespace) -> int:
    from citecell.synth import generate

    keyset = KeySet.model_validate_json(Path(args.keyset).read_text(encoding="utf-8"))
    difficulty = DifficultyConfig.model_validate_json(Path(args.difficulty).read_text(encoding="utf-8"))
    formats = [DocFormat(f.strip()) for f in args.formats.split(",") if f.strip()]
    config = GenerationConfig(
        seed=args.seed,
        n_docs=args.n_docs,
        formats=formats,
        keyset=keyset,
        difficulty=difficulty,
    )
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    golds = [sample.gold for sample in generate(config, out)]
    gold_path = out / "gold.json"
    gold_path.write_text(canonical_json(golds), encoding="utf-8")
    print(f"生成文档: {len(golds)}  金标准: {gold_path}")
    return 0


# ---------------------------------------------------------------- eval
def _cmd_eval(args: argparse.Namespace) -> int:
    from citecell.eval import CiteCellEvaluator, dataset_sha256, render_json, render_markdown
    from citecell.models import GoldDocument
    from citecell.parsing import build_default_registry

    keyset = KeySet.model_validate_json(Path(args.keyset).read_text(encoding="utf-8"))
    result = RunResult.model_validate_json(Path(args.results).read_text(encoding="utf-8"))
    gold = [GoldDocument.model_validate(g) for g in json.loads(Path(args.gold).read_text(encoding="utf-8"))]

    registry = build_default_registry()
    parsed = {}
    docs_dir = Path(args.docs_dir)
    for path in sorted(p for p in docs_dir.iterdir() if p.suffix.lower() in _DOC_SUFFIXES):
        try:
            doc = registry.for_path(path).parse(path)
        except Exception as exc:  # 解析失败只记录类型，文档视为不可用
            logger.warning("评测跳过无法解析的文档（%s）", type(exc).__name__)
            continue
        parsed[doc.info.doc_id] = doc

    # dataset_id 必须以来源前缀开头（如 synthetic:），前缀取自金标准的 source。
    source = gold[0].source.value if gold else "synthetic"
    evaluator = CiteCellEvaluator(keyset, dataset_id=f"{source}:{dataset_sha256(gold)[:16]}")
    report = evaluator.evaluate(result, gold, parsed=parsed)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    (out / "eval.json").write_text(render_json([report]), encoding="utf-8")
    (out / "eval.md").write_text(render_markdown([report]), encoding="utf-8")
    print(f"评测输出: {out}")
    return 0


# ---------------------------------------------------------------- parser
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="citecell", description="可溯源的多文档键值抽取（PDF / Word / Excel）")
    sub = parser.add_subparsers(dest="command", metavar="命令")

    ex = sub.add_parser("extract", help="对文档运行抽取流水线（需要 OpenAI 兼容服务地址）")
    ex.add_argument("paths", nargs="+", help="输入文件（.pdf/.docx/.xlsx）")
    ex.add_argument("--keyset", required=True, help="KeySet JSON 文件")
    ex.add_argument("--base-url", required=True, help="OpenAI 兼容服务地址，如 http://localhost:8080/v1")
    ex.add_argument("--model", required=True, help="模型名")
    ex.add_argument("--profile", choices=PROFILE_NAMES, help="档位预设（cpu-lite/cpu-std/gpu-std/gpu-ref）")
    ex.add_argument("--allow-remote-backend", action="store_true", help="允许非 localhost 后端（数据出境，默认禁止）")
    ex.add_argument("--max-concurrency", type=int, default=2)
    ex.add_argument("--max-transport-retries", type=int, default=3)
    ex.add_argument("--max-semantic-retries", type=int, default=None)
    ex.add_argument("--cache-dir", default=str(DEFAULT_CACHE_ROOT), help="请求缓存目录（应被 git 忽略）")
    ex.add_argument("--no-cache", action="store_true")
    ex.add_argument("--replay-only", action="store_true", help="只用缓存，未命中即失败")
    ex.add_argument("--record-filenames", action="store_true", help="在清单中记录文件名（默认不记录）")
    ex.add_argument("--corrections", help="人工修正 JSONL（只读，用于导出的「人工修正」工作表）")
    ex.add_argument("--out", default=str(DEFAULT_OUT_ROOT), help="输出根目录")
    ex.add_argument("--run-id", default=None)
    ex.set_defaults(func=_cmd_extract)

    sy = sub.add_parser("synth", help="生成合成文档与金标准")
    sy.add_argument("--keyset", required=True)
    sy.add_argument("--difficulty", required=True, help="DifficultyConfig JSON（如 configs/synth/medium.json）")
    sy.add_argument("--seed", type=int, default=0)
    sy.add_argument("--n-docs", type=int, required=True)
    sy.add_argument("--formats", default="docx,xlsx", help="逗号分隔：docx,xlsx,pdf")
    sy.add_argument("--out", required=True)
    sy.set_defaults(func=_cmd_synth)

    ev = sub.add_parser("eval", help="对 results.json 按金标准计算评测指标")
    ev.add_argument("--results", required=True)
    ev.add_argument("--gold", required=True, help="金标准 JSON（synth 输出的 gold.json）")
    ev.add_argument("--keyset", required=True)
    ev.add_argument("--docs-dir", required=True, help="与金标准对应的文档目录（用于换算原生位置）")
    ev.add_argument("--out", required=True)
    ev.set_defaults(func=_cmd_eval)
    return parser


def _format_validation_error(exc: ValidationError) -> str:
    """仅格式化字段位置与错误类型，绝不输出原始输入值、额外键名或校验器回显内容。"""
    items: list[str] = []
    for err in exc.errors(include_input=False, include_url=False, include_context=False):
        etype = str(err.get("type", "validation_error"))
        raw_loc = err.get("loc", ())
        if etype == "extra_forbidden" and raw_loc:
            loc_parts = [*(str(p) for p in raw_loc[:-1]), "<extra>"]
        else:
            loc_parts = [str(p) for p in raw_loc]
        loc_str = ".".join(loc_parts) or "<root>"
        items.append(f"{loc_str}:{etype}")
    summary = ", ".join(items[:10])
    if len(items) > 10:
        summary += f" (+{len(items) - 10} more)"
    return f"数据校验失败（{exc.title}）：{summary}"


def main(argv: Sequence[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 2)
    if not hasattr(args, "func"):
        parser.print_help()
        return 2
    try:
        return int(args.func(args))
    except ValidationError as exc:
        print(f"错误（ValidationError）：{_format_validation_error(exc)}", file=sys.stderr)
        return 2
    except json.JSONDecodeError as exc:
        print(f"错误（JSONDecodeError）：JSON 解析失败（行 {exc.lineno} 列 {exc.colno}）", file=sys.stderr)
        return 2
    except (UnsupportedDocumentError, BackendError, ValueError, OSError) as exc:
        print(f"错误（{type(exc).__name__}）：{str(exc)[:300]}", file=sys.stderr)
        return 2
    except Exception as exc:
        print(f"内部错误（{type(exc).__name__}）", file=sys.stderr)
        return 1


__all__ = ["build_parser", "main"]
