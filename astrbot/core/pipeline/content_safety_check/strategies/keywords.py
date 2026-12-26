import re

from . import ContentSafetyStrategy


class KeywordsStrategy(ContentSafetyStrategy):
    def __init__(self, extra_keywords: list) -> None:
        # Patterns are administrator-defined regular expressions.
        self.keywords = [re.compile(pattern) for pattern in extra_keywords or ()]

    def check(self, content: str) -> tuple[bool, str]:
        for keyword in self.keywords:
            if keyword.search(content):
                return False, (
                    "Content safety check failed because a blocked keyword was matched."
                )
        return True, ""
