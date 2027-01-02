"""模本の判定。模本・模写・写本などは、制作年代が明治以降でも収録する（AGENT.md 2.3）。"""

import re

# 写真などによる複製・レプリカは含めない。「写し」「○○写茶碗」のような作風の写しは判定しない
_COPY = re.compile(r"模本|摸本|模写|摸写|臨写|臨模|摹本|模造|復元模写|写本")


def is_copy(*names: str | None) -> bool:
    return any(n and _COPY.search(n) for n in names)
