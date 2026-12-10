name: facts-bot
on:
  schedule:
    - cron: "*/15 * * * *"
  workflow_dispatch:
    inputs:
      force:
        description: "Жаңа черновикті бірден жіберу (тест)"
        type: boolean
        default: false

permissions:
  contents: write

concurrency:
  group: facts-bot
  cancel-in-progress: false

jobs:
  run:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-python@v5
        with:
          python-version: "3.12"
      - name: Run bot
        env:
          TG_TOKEN: ${{ secrets.TG_TOKEN }}
          OWNER_ID: ${{ secrets.OWNER_ID }}
          THREADS_TOKEN: ${{ secrets.THREADS_TOKEN }}
          THREADS_USER_ID: ${{ secrets.THREADS_USER_ID }}
          FORCE: ${{ inputs.force && '1' || '' }}
        run: python bot.py
      - name: Save state
        run: |
          git config user.name "facts-bot"
          git config user.email "bot@users.noreply.github.com"
          git add state.json
          git diff --staged --quiet || (git commit -m "state" && git push)
