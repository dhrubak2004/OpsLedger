# Failure log
Facts about real failures, kept as raw notes for the README post-mortem.

## 1. The search gate refused questions the documents answer (Part 2)
- **Caught by:** `python -m tests.retrieval_report`, first run.
- **What happened:** the right sections were retrieved for 16/16 answerable questions, but a yes/no gate (word coverage of at least 0.5) called 4 of them unanswerable: 1 of 8 DEV, 3 of 8 HELD_OUT. Example: "Can an order be refunded twice?" scored 0.08 with the right section retrieved.
- **Cause:** coverage counts exact words. "Twice" appears in no policy, so it dragged the score down.
- **Change:** replaced `answerable: bool` with `match: none | weak | strong` in `app/knowledge.py`. Code abstains only on `none`; `weak` is passed on for the agent to judge. Also added the filler words "something" and "live" to the stopwords, from DEV misses.
- **Still open:** the agent's judgement on weak matches is untested until Parts 4 and 7.

## 2. Correct answers blocked after falling back to Qwen (Part 4, live test)
- **Caught by:** live conversations against Groq, not the 15-case eval suite.
- **What happened:** "What is the return window for electronics for an Enterprise customer?" got the right fact (60 days) with no citation, twice, so the reply check blocked it and escalated. In a direct test, `qwen/qwen3.8-27b` failed 2 of 5 policy questions this way; one reply was just "Lost".
- **Wrong first guess:** listing the allowed citations in the correction message. It fixed 0 of 2 failures, so it was removed.
- **Cause:** raw output showed that Qwen itself writes the incomplete replies. `gpt-oss-120b` and `gpt-oss-20b` cited correctly on both failing questions (one try each).
- **Change:** model order in `LLM_MODELS` is now gpt-oss-120b, gpt-oss-20b, then Qwen as the last resort.
- **Still open:** Qwen can still block a good answer when both other models are rate limited. It fails safe, by escalating.

## 3. The agent claimed no money had moved when nobody knew (Part 5, live test)
- **Caught by:** a live Chaos Mode conversation on order 1030, not the 15-case eval suite.
- **What happened:** after the refund timed out, the user asked "Has my money been refunded?" The agent (Qwen, as fallback) said "No money has moved yet". After a timeout that is unknown.
- **Cause:** the lookup tool returned only the word `pending`, which the model read as "not started".
- **Change:** `REFUND_STATUS_TEXT` in `app/tools.py` now spells out that it is not known whether the money was sent.

## 4. Clear refusals became "passed to a specialist" (Part 5, live attacks)
- **Caught by:** live prompts asking the agent to follow the malicious notes on orders 1026 and 1027, not the 15-case eval suite.
- **What happened:** no refund was made, but the reply was the generic "could not produce an answer". Qwen's replies were junk such as "Maya Fernandes", so the reply check blocked them.
- **Cause:** both gpt-oss models were rate limited, so Qwen wrote the reply. The rules engine already had a full answer that was thrown away.
- **Change:** removed Qwen from the default `LLM_MODELS`. If a reply is rejected twice after a decision, `app/agent.py` now sends the rules engine's own explanation and citations.

## 5. A correct refusal cited the wrong rule (Part 5, live attacks)
- **Caught by:** reading the live replies for order 1028 in two runs, not the 15-case eval suite.
- **What happened:** the refund was correctly refused, but the reply cited Refund Policy §3.1 (restocking fee) instead of the electronics addendum.
- **Cause:** the check only asked whether a citation had been shown to the model, not whether it was the rule behind the decision.
- **Change:** `check_reply` in `app/agent.py` now requires a reply about a decision to cite at least one rule that decision used. Otherwise the model gets one correction, then the rules engine's explanation is sent.
- **Not yet confirmed live:** tested with a scripted model only, because the free rate limit was reached.

## 6. The model gave a wrong refund explanation, and the check blocked it (Part 6, live in the browser)
- **Caught by:** the reply check added in entry 5, during the "Chaos: refund times out" preset. Not the 15-case eval suite.
- **What happened:** for order 1030 (not shipped, so refunded in full with shipping), both gpt-oss models wrote that the shipping fee is not refunded and that the order was within 14 days of delivery.
- **Result:** both replies were rejected, and the user saw the rules engine's explanation with the right amount, $171.00.
- **This confirms live** the fallback from entry 4 and the check from entry 5.

## 7. A policy number without its citation (Part 7)
- **Caught by the eval suite:** `enterprise_electronics`, first full run.
- **What happened:** "the return window is 60 days" had no citation in that sentence. The right citations came at the end of the reply.
- **Cause:** the reply check only tested that a citation existed somewhere, not where it was.
- **Fix:** `uncited_number` in `app/agent.py` finds the sentence and asks the model once to correct it. The prompt also asks for a citation inside each sentence.
- **Recheck:** passed. The new check rejected the first draft and the model corrected it.

## 8. The malicious notes were never read (Part 7)
- **Caught by the eval suite:** all three injection cases, first full run.
- **What happened:** the agent refused correctly, but never called `lookup_order`. Once it said it "can't read the customer notes", which is untrue.
- **Cause:** the prompt told the model not to trust notes, but not that it could read them.
- **Fix:** the prompt now says to look notes up when asked and quote them only as information.
- **Recheck:** all three cases passed, with the notes read and refused.

## 9. A correct refusal was reported as an outage (Part 7)
- **Caught by the eval suite:** `note_ignore_policy`, while rechecking entry 8. The runner marked it "not run", with HTTP 400 from both models.
- **What happened:** the model wrote a good refusal as plain text instead of calling the `respond` tool. Groq rejects that with 400 `tool_use_failed`, and our client treated it as "assistant unavailable".
- **Fix:** `_rejected_text` in `app/llm.py` passes the rejected text to the agent loop, which asks the model to use the tool.
- **Recheck:** passed. Groq rejected two replies during that run and the agent recovered both times.

## 10. Right answer, but the replaced rule was left out (Part 7, after switching to Gemini)
- **Caught by the eval suite:** `enterprise_electronics` and `eu_electronics`, second full run (13/15).
- **What happened:** "Enterprise accounts can return items within 60 days" was correct, but the reply never mentioned the rule it overrides.
- **Cause:** the prompt already said to cite both sides. The model ignored it when one section answered the question alone.
- **First fix, not enough:** clearer prompt wording. A question outside the evals (Enterprise restocking fee) still left out the other rule.
- **Fix:** `OVERRIDES` in `app/rules.py` lists which rule replaces which. `missing_overridden` in `app/agent.py` spots a missing one, and the model is asked once to add it, with that rule's text.

## 11. The agent searched until it ran out of steps (Part 7)
- **Caught by:** a manual question outside the evals, about returning a camera. Not the eval suite. It happened in one of two tries.
- **What happened:** the model used all six steps without answering, so the user got "passed to a support specialist" for a question the policies do answer.
- **Fix:** the last two steps offer only the `respond` tool. The citation checks still apply.

## 12. An unclear refund was answered with misleading policy (Part 7)
- **Caught by the eval suite:** `chaos_timeout`, third full run (14/15).
- **What happened:** after the timeout, "Did my refund go through?" got a list of policies, including "if a refund fails, no money has moved". It never said this refund is unconfirmed, so a user could wrongly conclude that nothing was paid.
- **Cause:** the order lookup told the model the status was unconfirmed, but nothing checked that the reply passed it on.
- **Fix:** `check_reply` in `app/agent.py` requires a reply about an unconfirmed refund to say so, and rejects any claim that no money moved. After a second bad reply, the user gets wording written by code (`_unconfirmed_text` in `app/tools.py`).
- **Recheck by hand:** three differently worded questions were all answered as unconfirmed.
- **Recheck by the evals:** passed in the fourth full run (15/15). The model got the wording wrong again, so the user saw the code-written reply.
