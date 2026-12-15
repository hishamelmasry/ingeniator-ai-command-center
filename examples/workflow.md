# Synthetic task walkthrough

Run the following in order in a fresh checkout. Use a new task ID on repeats.
The owner keeps the ledger private and runs the commands below. Generate a
fresh random token in a password manager and keep it private. At each command
with --token-stdin, provide the same token. In an interactive terminal ACC
prompts `Claim token:` and does not echo the input; with redirected input it
reads one line. Never put the token in a command line, shell history, logs,
or the task brief.

    python -m acc.tasks init
    python -m acc.tasks task-create --id DEMO-1 --title "Add sample greeting" --project DEMO --agent glm --review-required --actor owner
    python -m acc.tasks task-status --id DEMO-1 --status PLANNED --actor owner
    python -m acc.tasks task-status --id DEMO-1 --status AWAITING_APPROVAL --actor owner
    python -m acc.tasks approve --id DEMO-1 --actor owner
    python -m acc.tasks claim --id DEMO-1 --agent glm --token-stdin

Hand the task to a worker of your choice in a separate workspace (ACC does not
launch it) and ask it to add a greeting to a synthetic example.
After receiving the change, record the handoff to review.

    python -m acc.tasks task-status --id DEMO-1 --status AWAITING_REVIEW --actor glm --token-stdin

Have a separate reviewer inspect the resulting change and report an outcome.
The owner records the outcome in the ledger.

    python -m acc.tasks review --id DEMO-1 --actor reviewer --outcome approved
    python -m acc.tasks task-show --id DEMO-1

Record the engineering decision behind the task and link it to DEMO-1.
--project is optional here: a record linked to a task inherits the task's
project. task-show lists linked memory records for the task.

In bash or zsh:

    python -m acc.tasks decision-register --title "Keep the greeting inline" \
        --body '{"choice": "inline string", "alternatives": ["template file"]}' \
        --project DEMO --task DEMO-1 --actor owner

In Windows PowerShell, use one line; `--%` passes the rest of the line to
Python unchanged:

    python -m acc.tasks --% decision-register --title "Keep the greeting inline" --body "{\"choice\": \"inline string\", \"alternatives\": [\"template file\"]}" --project DEMO --task DEMO-1 --actor owner

Then:

    python -m acc.tasks task-show --id DEMO-1
