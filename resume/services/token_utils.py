"""
Token-reduction utilities — no LLM calls, pure string processing.
Run these on content before sending to any model.
"""
import difflib
import re


def compress_text(text: str) -> str:
    """
    Reduce token count without losing information:
      - Collapse 3+ consecutive blank lines → one blank line
      - Strip trailing whitespace from every line
      - Remove leading/trailing blank lines from the whole block
    Keeps single blank lines (section separators) intact.
    """
    lines = text.splitlines()
    # Strip trailing whitespace per line
    lines = [l.rstrip() for l in lines]
    # Collapse consecutive blank lines
    result = []
    blank_run = 0
    for line in lines:
        if line == '':
            blank_run += 1
            if blank_run <= 1:
                result.append(line)
        else:
            blank_run = 0
            result.append(line)
    return '\n'.join(result).strip()


def compress_resume(text: str) -> str:
    """
    Compress a master resume for LLM input.
    More aggressive than compress_text: removes blank lines between
    bullet points under the same role (they don't add structure).
    """
    text = compress_text(text)
    # Collapse blank lines that sit between two bullet lines
    text = re.sub(r'(^- .+)\n\n(- )', r'\1\n\2', text, flags=re.MULTILINE)
    return text


def diff_against_master(master_text: str, tailored_text: str, context: int = 2) -> str:
    """
    Compact unified diff of a tailored resume against its master resume.
    Tailored resumes mostly repeat their master's wording, so a diff carries
    the same analytical signal (what the model actually changed) as the full
    text at a fraction of the tokens. Falls back to full text when there's no
    shared structure worth diffing (e.g. wildly different lengths).
    """
    master_lines = master_text.splitlines()
    tailored_lines = tailored_text.splitlines()
    diff_lines = list(difflib.unified_diff(master_lines, tailored_lines, lineterm='', n=context))
    diff_body = '\n'.join(diff_lines[2:])  # drop the --- / +++ file-header lines
    if len(diff_body) >= len(tailored_text):
        return tailored_text
    return diff_body


def token_estimate(text: str) -> int:
    """
    Rough token estimate: ~4 chars per token (cl100k heuristic).
    Good enough for logging — not for billing.
    """
    return max(1, len(text) // 4)
