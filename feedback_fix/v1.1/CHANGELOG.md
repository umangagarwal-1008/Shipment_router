# Prompt version v1.1

Trigger: dispatcher feedback on TC004 (Corporate, Electronics, $3,500, late risk, delay 2 days).
v1.0 escalated after two failed validations. Expected decision is expedite (priority rule 2).

Root cause seen in the LangSmith trace (confirm on your own trace before merging): the validator
treated POL-006 (Electronics) as a conflict with rule 2, although rules are first match wins and
rule 3 only applies to delays over 2 days.

Changes:
- validate.yaml: added RULE PRECEDENCE section (first match wins, lower rules are not conflicts,
  rule 3 threshold is strictly > 2 days, extra relevant citations are fine, when to escalate).
- draft.yaml: added RULE SELECTION section (state the matched rule, cite its policy first).
- redraft.yaml: keep the first matching rule's decision when revising.
- priority_rules.txt, classify.yaml, router_system.txt, judge.yaml: unchanged.
