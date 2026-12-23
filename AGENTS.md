# Agent guidance

Start with [README.md](README.md) and the upstream [contributing guide](https://github.com/hasadna/open-bus-pipelines/blob/main/CONTRIBUTING.md).

For ride-evidence work, read [docs/ride-quality.md](docs/ride-quality.md), run the offline tests, and keep a planned-trip denominator separate from SIRI assignments. Do not start any scheduler, write to a production database, or run an unbounded live query as part of a test. Prefer small offline fixtures; any live diagnostic must be explicitly scoped and report caps/errors rather than silently treating them as empty data.
