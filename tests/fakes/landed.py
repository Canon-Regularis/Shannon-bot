"""What landed below a pull request, for a caller that only asks. Issue #349."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from shannon.domain.models import RepositorySnapshot


class FakeLanded:
    """Answers `below` with the pull requests these commits came with, and their commits."""

    def __init__(self, commits: Mapping[str, int] | None = None) -> None:
        self.commits = dict(commits or {})
        self.error: Exception | None = None
        self.below_calls: list[tuple[str, int]] = []
        self.commit_calls: list[tuple[int, ...]] = []

    async def below(self, repository: RepositorySnapshot, number: int) -> Sequence[int]:
        self.below_calls.append((repository.full_name.lower(), number))
        return sorted(set(self.commits.values()))

    async def commits_of(
        self, repository: RepositorySnapshot, numbers: Sequence[int]
    ) -> Mapping[str, int]:
        self.commit_calls.append(tuple(numbers))
        if self.error is not None:
            raise self.error
        return {sha: number for sha, number in self.commits.items() if number in numbers}
