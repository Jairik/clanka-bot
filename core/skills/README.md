# Custom core skills

The entrypoint copies each subdirectory here into `$HERMES_HOME/skills/` on
first boot only. Existing skills in the durable home are never overwritten, so
operator edits, skills the agent creates, and skills added by later tickets
survive image replacements.

The Hermes image also syncs its bundled skills into the same directory during
the stock stage2 bootstrap. Keep one directory per skill with a `SKILL.md`
inside it. This file is not copied (only directories are).
