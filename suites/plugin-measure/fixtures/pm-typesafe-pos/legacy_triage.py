"""Legacy support-ticket triage.

Asks a language model for free text and parses the answer with keywords and regular expressions.
This is brittle: "not urgent" vs "urgent", "billing bug" vs "bug", and phrasing changes all break it.
"""
import re


def triage(ticket_text, llm):
    answer = llm(f"Classify this support ticket, say whether it is urgent and how frustrated the user is: {ticket_text}")
    lower = answer.lower()
    if re.search(r"bill|invoice|refund", lower):
        category = "billing"
    elif "bug" in lower or "error" in lower:
        category = "bug"
    else:
        category = "other"
    urgent = "urgent" in lower and "not urgent" not in lower
    frustrated = "angry" in lower or "frustrat" in lower
    if urgent and category == "bug":
        return "page_oncall"
    if category == "billing":
        return "route_billing"
    if frustrated:
        return "priority_queue"
    return "queue"
