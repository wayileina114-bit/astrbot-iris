import re

from . import ContentSafetyStrategy


class KeywordsStrategy(ContentSafetyStrategy):
    def __init__(self, extra_keywords: list) -> None:
        # Patterns are administrator-defined regular expressions.
        self.keywords = []
        for pattern in extra_keywords or ():
            if not isinstance(pattern, str) or not pattern:
                continue
            try:
                self.keywords.append(re.compile(pattern))
            except re.error:
                from astrbot import logger

                logger.warning("Invalid moderation regex, treating it as a literal.")
                self.keywords.append(re.compile(re.escape(pattern)))

    def check(self, content: str) -> tuple[bool, str]:
        for keyword in self.keywords:
            if keyword.search(content):
                return False, (
                    "Content safety check failed because a blocked keyword was matched."
                )
        return True, ""
