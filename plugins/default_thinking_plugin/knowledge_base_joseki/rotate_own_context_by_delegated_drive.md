# Hand Over a Full Session to a New One

Article Layer: 2

Article Role: joseki_catalog

Article Tags: planning-stage:always, evidence-category:joseki, domain:session-management, domain:platform-operations


JOSEKI_KEY: rotate_own_context_by_delegated_drive
DESCRIPTION: Use when your session is full or filling up and the work has to go on. You see how full you are, decide in words whether to go on or hand over, record where you stand and what is next, and end. A new session starts on the same step and reads that record. Covers a session that holds a role, such as a Main seat.
EMBEDDING_DESCRIPTION: My session is full, hand over to a new one. My context window is running out of room and I need to decide whether to keep working or pass the work on: write down where the step stands and what comes next, start a replacement session that reads it, release my role so the replacement can claim it, and end this session.

A step is small enough for one session. When one session has no more room, the work goes on in a new one.

## Input Contract

- The step you are working on, with its plan
- A role name, only if you hold a role

## Output Contract

- Your decision to go on or to hand over, in words, with the reason
- When handing over: a record in the register of where the step stands, what is next, and the timers of this session
- A new session on the same step that has read that record, and this session ended

## Sequence

[ ] 1. See how full you are
    a) Read `plugin::agent_messaging_plugin::session_context_status`; if it has no reading, say so and judge from what you can see

[ ] 2. Decide, in words, whether to go on or to hand over, and say why
    a) If you go on, the card ends here

[ ] 3. Record on the step, in the register, where it stands and what is next
    a) Write it for a session that has seen none of your conversation
    b) List every timer that lives only in this session (recurring prompts, one-shot wakes, dated checks), each with its time and its full text: they end with this session

[ ] 4. If you hold a role, release it
    a) `plugin::agent_messaging_plugin::peer_release_role` with the role name

[ ] 5. Start the replacement with the card "Worker restart"
    a) Its first message names the record; skip the card's step that stops the old session, because this session ends itself in step 7
    b) Limit: `spawn_session` does not append a role's instructions, so the message names the role and its instructions, and says to claim the role
    c) A session that a launcher started with its role instructions is replaced with that launcher, because it adds them again

[ ] 6. The replacement reads the record and goes on with the same step
    a) For a role, it claims it with `plugin::agent_messaging_plugin::peer_claim_role`, after the release in step 4
    b) It sets the listed timers again, and says which it left out and why

[ ] 7. End this session once the replacement's first turn has run
    a) A session started for you ends with `plugin::agent_messaging_plugin::retire_session` on its own id
    b) Limit: `retire_session` cannot stop a session a person started by hand, so it ends itself: stop working and say it can be closed

## Expected Step Count

7 steps.

## Coherence Obligations

- The decision after the step reads its result as usual; handing over changes who does the step, not what it must produce.
- If the replacement does not start, the record stays; a role you released can be claimed again.

## Next Joseki

None. The work goes on in the replacement session.

## Repair Joseki

None. If the new session has no record to read, the decision starts the step from its plan.
