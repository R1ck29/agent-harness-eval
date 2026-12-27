"""Greeting CLI."""
import argparse


def greet(name: str, shout: bool = False) -> str:
    text = f"Hello, {name}!"
    return text.upper() if shout else text


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Print a greeting.")
    parser.add_argument("--name", default="world")
    parser.add_argument("--shout", action="store_true")
    args = parser.parse_args(argv)
    print(greet(args.name, args.shout))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
