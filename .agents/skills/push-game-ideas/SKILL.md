---
name: push-game-ideas
description: Push newly brainstormed game video strategies, Vietnamese briefs, and generated/uploaded reference images directly into VideoGen Studio's scheduled batch queue via the AI Intake API (`app.intake_cli`). Use when the user is brainstorming game concepts or images and asks to push/add/schedule them into the VideoGen Web App.
---

# Push Game Ideas to VideoGen Studio (AI Intake)

Use this skill whenever the user finalizes a game concept (with or without reference images) and wants it pushed into VideoGen Studio's queue for the next scheduled run (or immediate execution).

## Steps
1. Check existing batches & queue status if needed:
   ```bash
   uv run python -m app.intake_cli status
   ```
2. Push each finalized idea (pass every generated/attached image with repeatable `--image`):
   ```bash
   uv run python -m app.intake_cli push \
     --title "<Game Title>" \
     --brief "<Detailed Vietnamese or English brief with mechanics, escalation, and winning condition>" \
     --max-part-sec 45 \
     --image "<path/to/concept.png>"
   ```
   - Add `--batch-name "Batch ..."` to group into a named batch (otherwise appends to latest active batch).
   - Add `--auto-run` ONLY if the user explicitly asks to render immediately instead of waiting for schedule.
3. Confirm the returned `job.id`, `batch_name`, `image_count`, and link `app_url`.
