"""README.md -> Markdown for the Docker Hub overview (no HTML layout, absolute links)."""
import re
import sys

RAW = "https://raw.githubusercontent.com/Ehnkode/Mountarr/main/"
BLOB = "https://github.com/Ehnkode/Mountarr/blob/main/"


def header(html):
    out = []
    for tag, inner in re.findall(r"<(h1|p)[^>]*>(.*?)</\1>", html, re.S):
        imgs = re.findall(r'<img[^>]*src="([^"]+)"[^>]*alt="([^"]*)"', inner)
        if imgs:
            out += [f"![{alt}]({src})" for src, alt in imgs if "logo" not in alt.lower()]
            continue
        text = re.sub(r'<a href="([^"]+)">(.*?)</a>', r"[\2](\1)", inner)
        text = re.sub(r"</?b>", "**", text).strip()
        out.append(f"# {text}" if tag == "h1" else text)
    return "\n\n".join(out)


def main(src, dst):
    text = open(src, encoding="utf-8").read()
    head, sep, body = text.partition("\n---\n")
    if sep:
        text = header(head) + "\n" + body
    text = re.sub(r"<details><summary>(.*?)</summary>", r"### \1", text)
    text = re.sub(r"\n</details>\n", "\n", text)
    text = re.sub(r"(\]\()(docs/[^)]+)", lambda m: m[1] + RAW + m[2], text)
    text = re.sub(r"\]\((?!https?:|#|mailto:)([^)]+)\)", lambda m: "](" + BLOB + m[1] + ")", text)
    open(dst, "w", encoding="utf-8").write(text)


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
