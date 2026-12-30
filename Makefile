PYTHON ?= python3

.PHONY: test render qualify demo-start demo-reset demo demo-stop demo-status

test:
	$(PYTHON) -m unittest discover -s tests -v

render:
	$(PYTHON) scripts/render_config.py

qualify: test
	bash scripts/run-qualification.sh

demo-start:
	bash scripts/demo.sh start

demo-reset:
	bash scripts/demo.sh reset

demo:
	bash scripts/demo.sh walkthrough

demo-stop:
	bash scripts/demo.sh stop

demo-status:
	bash scripts/demo.sh status
