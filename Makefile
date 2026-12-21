# Video tooling only. The harness itself has no build step.
.PHONY: demo-video

# Engineer demo: VHS recording in a sandbox with a stub proxy (see demo/demo.tape).
demo-video:
	vhs demo/demo.tape
	demo/teardown.sh
