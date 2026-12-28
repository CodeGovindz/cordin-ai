# Task 14 findings: scoring a harness with AgentCore Evaluations

Run 2026-12-28 in us-east-1. Script: `backend/spikes/t14_eval.py` (`run` and `flush`). Raw
results: [measurements.jsonl](measurements.jsonl). It published a temporary help desk agent
with no tools, ran its harness with the invoker's machine token, read the telemetry from
CloudWatch and called `Evaluate`. It deleted what it created.

## Findings

**F106. `Evaluate` needs the spans and the message text.** Spans are in `aws/spans` (30-day
retention in this account) and carry no message text. The text (system prompt, message,
answer) is in log records in the harness's runtime log group. With spans alone the call
failed with `LogEventMissingException`.

**F107. Stopping the session right after the answer usually loses the message text.** Cordin
stops each session as soon as the run ends. 7 of 9 such runs never got their log records
(1 of 3, then 6 of 6). Sessions stopped 15 s later lost none of 6, and sessions left to
idle out lost none of 6. No export error was logged. So ordinary invocations mostly leave no
message text in CloudWatch.

**F108. Telemetry is readable within a minute.** Spans and text of the two timed sessions
that kept their text were there at the first look, 20 s and 55 s after their runs.

**F109. Without a stated expectation, the judge fails a correct refusal.** The agent was
told to refuse anything off topic, and refused to write a poem.
`Builtin.Helpfulness`, `Builtin.Correctness` and `Builtin.GoalSuccessRate` all scored 0.
`Builtin.InstructionFollowing` scored 1, reading only the user's message and not the system
prompt.

**F110. With a stated expectation, the scores follow it.** `Builtin.GoalSuccessRate` with an
assertion scored 1 for the true statement and 0 for the false one, in both cases tried.
`Builtin.Correctness` with an expected response scored 1 for both. An expected response must
name a trace; an assertion names the session.

**F111. One score takes 3 to 5 s and 800 to 1,400 tokens.** Publishing took 254 s.

## The product test

Run 2026-12-28 with `backend/spikes/t14_product.py run`: an agent with a web connector and
four cases, one of which had to fail.

**F112. The gate works through the product.**

| Step | Result |
|---|---|
| Version 1, four cases | Three passed, the failing one failed: `evaluation_failed` |
| Invoke while held | `agent_not_published` |
| Owner overrides with a reason | Live; invoke answered; the report counted 1 run |
| Version 2 without the failing case | Live without anyone approving |
| Scores of an agent that called its tool | 1.0 for both cases with `expect` |
| Log groups after the cases | 7-day retention |
| After deleting | No harness, log group, gateway target, agent role or web host item |

Asked "What is 3 plus 3?" after the override, the model declined although the instructions
allow sums. The same instructions passed "2 plus 2" in both versions.

**F113. The gate adds seconds, not minutes.** The builds took 250 and 243 s. Running the
cases then took 21 s (four) and 15 s (three). Scores arrived 12 s after that.

**F114. A case costs little.** Case runs were 1,198 to 4,356 micro-USD, including 2,000
for a score. Version 1's four cases cost 10,601.

## Not tested here

- A stop delay shorter than 15 s.
- Ten cases at once.
