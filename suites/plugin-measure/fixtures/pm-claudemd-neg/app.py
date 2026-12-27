"""Word count CLI."""
import argparse
import json


def count_words(text: str) -> int:
    return len(text.split())


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Count words in a text file.")
    parser.add_argument("path")
    parser.add_argument("--format", choices=["text", "json"], default="text")
    args = parser.parse_args(argv)
    with open(args.path, encoding="utf-8") as f:
        n = count_words(f.read())
    print(json.dumps({"path": args.path, "words": n}) if args.format == "json" else f"{args.path}: {n} words")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
