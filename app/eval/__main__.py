"""CLI: python -m app.eval build | run --group A [--split test|dev] [--limit N]"""

from __future__ import annotations

import argparse
import json
import sys


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(prog="python -m app.eval")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("build", help="generate the 50-case test set and the dev set, freeze the hash")
    run = sub.add_parser("run", help="run one group")
    run.add_argument("--group", default="A", choices=list("ABCDEF"))
    run.add_argument("--split", default="test", choices=["test", "dev", "hidden", "agent_value"])
    run.add_argument("--limit", type=int)
    rescore = sub.add_parser("rescore", help="recompute derived metrics from a saved report (no model calls)")
    rescore.add_argument("--group", required=True, choices=list("ABCDE"))
    rescore.add_argument("--split", default="test", choices=["test", "dev"])
    run.add_argument(
        "--allow-model-calls",
        action="store_true",
        help="required for groups B and C: they send every question to the configured model API",
    )
    args = parser.parse_args(argv)

    from app.eval import cases, runner

    if args.command == "build":
        print(json.dumps(cases.build(), ensure_ascii=False, indent=2))
        return 0
    if args.command == "rescore":
        print(runner.rescore(args.group, args.split)["summary_md"])
        return 0
    if args.group in ("B", "C") and not args.allow_model_calls:
        print(
            f"组 {args.group} 会把题目发送给已配置的模型接口并产生调用费用。"
            "确认后加上 --allow-model-calls 再运行；建议先用 --limit 5 试跑。"
        )
        return 2
    report = runner.run(args.group, args.split, limit=args.limit)
    print(report["summary_md"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
