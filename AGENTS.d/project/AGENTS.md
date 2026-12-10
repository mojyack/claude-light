# per-project rules
- put temporary files in /tmp/claude-light/

# harness features and tweaks
- keep two kinds of changes clearly apart:
  - harness features: work the same whatever the model is (agent loop, sessions, bash, view_image, sandbox, ...). always on, or a plain option.
  - tweaks (claude_light/tweaks.py, --tweaks / $CLAUDE_LIGHT_TWEAKS): changes that make some models perform better (trained tool formats, guards against a model's bad habits, ...). off by default; the user turns them on per model.
- do not put model-specific behavior in harness features; make it a tweak.
- record which tweaks to turn on for which model, and the evidence (experiment results), in docs/model-tune.md.
