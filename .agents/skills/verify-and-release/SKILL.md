---
name: verify-and-release
description: >-
  Use when finishing code, configuration, or documentation changes in RPI5_Agent_Docker
  to run lint, formatting, pytest, Docker Compose validation, Markdown checks, secret
  hygiene checks, and Jira key/comment updates before or after committing.
---

# Verify and Release Runbook (`RPI5_Agent_Docker`)

코드·설정·문서 변경을 커밋하거나 푸시하기 전에 아래 검증을 순서대로 실행합니다.

## Steps

1. **코드 품질 및 전체 테스트 실행**
   ```bash
   uv run --frozen ruff check .
   uv run --frozen ruff format --check .
   uv run --frozen pytest -q
   docker compose config --quiet
   ```
   * 하나라도 실패하면 수정 후 마지막 편집 이후 시점에 다시 실행합니다.

2. **마크다운 문법·링크·비밀 정보 점검**
   * 수정한 `.md` 파일의 본문에서 이스케이프되지 않은 `~` 쌍이 GFM 취소선으로 렌더링되지 않는지 확인합니다(백틱 내부 `` `0~100` ``에는 백슬래시를 넣지 않음).
   * `git diff`에서 `.env`, API 키, 비밀번호, 개인 PC 절대 경로가 포함되지 않았는지 확인합니다.

3. **커밋 및 푸시**
   * Jira 이슈 키가 있으면 커밋 메시지 앞부분에 포함합니다(예: `PJT-36 feat: ...`). GitHub 연동이 해당 키를 인식해 Jira `개발(Development)` 패널에 커밋을 자동 표시합니다.
   * `git push origin main` 후 GitHub Actions CI 통과 여부를 확인합니다.

4. **(Jira 연동 시) 중복 커밋 웹 링크 금지 · 필요 시 코멘트/문서 링크만 추가**
   * 커밋 메시지 `PJT-XX`로 `개발(Development)` 패널에 이미 연동되므로 `twg jira workitem link commit`으로 커밋 웹 링크를 중복 추가하지 않습니다.
   * 실기기 검증 수치처럼 diff만으로 보이지 않는 결과나 Confluence 설계 문서 링크가 필요할 때만 `twg jira workitem comment create` 또는 `twg jira workitem link page`를 사용합니다.
