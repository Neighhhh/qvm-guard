PYTHON ?= python3

.PHONY: test demo fuzz lint report fix clean

test:
	$(PYTHON) -m unittest discover -s tests -v

demo:
	PYTHONPATH=src $(PYTHON) -m qvm_guard demo --out demo-out

fuzz:
	PYTHONPATH=src $(PYTHON) scripts/fuzz.py --iterations 200000 --model-iterations 5000

lint:
	PYTHONPATH=src $(PYTHON) -m qvm_guard lint examples/mixed-criticality \
		--host examples/mixed-criticality/host.json \
		--root examples/mixed-criticality

report:
	PYTHONPATH=src $(PYTHON) -m qvm_guard report examples/mixed-criticality \
		--host examples/mixed-criticality/host.json \
		--root examples/mixed-criticality \
		--html report.html

fix:
	PYTHONPATH=src $(PYTHON) -m qvm_guard fix examples/mixed-criticality \
		--host examples/mixed-criticality/host.json \
		--root examples/mixed-criticality \
		--out fixed

clean:
	rm -rf demo-out fixed report.html
	rm -rf src/qvm_guard/__pycache__ tests/__pycache__
