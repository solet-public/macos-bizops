# End your own session when your session is done

Tags: knowledge:tag:plugin_reference, knowledge:tag:joseki, knowledge:tag:session_lifecycle, knowledge:tag:session_ended

Article Layer: 2

Article Role: operations_runbook

Article Tags: planning-stage:solet-lifecycle, evidence-category:operations-runbook, domain:local-solet, domain:agent-messaging, consumer_profile:both

Embedding Description: When your session is done, it ends itself: write your result and its completion first, report your own end with the session_ended verb, then type the exit command into your own tmux pane, with a fallback and a plain statement of what is measured and what is not.

When you need this: you are a worker or lane session and your session is done, finished or failed, and no one else is going to close it for you. Follow the card in order. The session is the authority on its own end, so no operator step is needed.

## Card: End your own session when your session is done

1. Write your result and the completion in one write, before anything else. Record them where your own brief says to record them, with the outcome, the evidence and anything you deliver, in a single write. The exit in step 3 ends your process, so anything you have not written by then is lost.
2. Report your own end with the solet's `session_ended` verb: `solet-bridge call plugin::agent_messaging_plugin::session_ended '{"agent_instance_id": "<your agent_instance_id>", "outcome": "finished"}'`. Send `outcome` as `finished` when your session's work is done or `failed` when it is not; any other value is refused with `parameter_invalid` before anything is written. Use the `agent_instance_id` your session was registered with. The solet makes no host check, because the session is the authority on its own end, and the report does not act on any host. Read the result: `ended` true means this call recorded your end, and `already_ended` true means the record was already ended and was left as it is.
3. Type the exit into your own pane: `tmux send-keys -t "$TMUX_PANE" '/exit' Enter`. The command is typed into the pane your session runs in. It is expected to wait in the prompt until your turn ends, and then your session exits gracefully. Send nothing after it; end your turn.
4. Fallback if the runtime does not take `/exit`: `tmux kill-session -t "=$(tmux display-message -p '#S')"`. This kills the whole tmux session, including every other window and pane in it, so use it only when your session is the only thing running there.
5. No tmux: stay idle. Do not guess at another way to stop. The operator pass flags a session that reported its end and is still running.

## What is measured and what is not

- Measured: the `session_ended` verb exists and behaves as step 2 says. Its definition (`session_ended.json` in this plugin) and its smoke test (`session_end_smoke.py`) record the outcome values, the refusal of any other outcome, and the already-ended case.
- Not measured here: that a typed `/exit` waits in the prompt until the turn ends. The design relies on it; no measurement of it is recorded in this article.
- Not confirmed: the exit command a Codex session accepts (`/exit` or `/quit`). It stays unconfirmed until the first live proof.
- Unknown: whether a session on another machine runs inside tmux. Read `$TMUX_PANE` before step 3; when it is empty, you are in the no-tmux case of step 5.

## Why a card and not a verb

A verb that types into a pane only reaches the host the solet runs on. This card works from inside the session in its own environment, which includes a session on another machine, so a session finds it by search and follows it. Related cards for acting on another worker are in the operations Joseki cards article: rotate a worker, restart a worker. This card is for ending yourself.
