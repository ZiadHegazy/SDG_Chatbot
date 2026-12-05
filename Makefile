.PHONY: up down update-urls reload-litellm test-leaks test-live demo-traffic load-test logs k8s-build k8s-up k8s-update-urls k8s-port-forward k8s-down

COMPOSE := docker compose
TEST_COMPOSE := docker compose -f docker-compose.yml -f docker-compose.test.yml
K8S_NS := telconova
KIND_CLUSTER := telconova

up:
	$(COMPOSE) up -d --build

down:
	$(COMPOSE) down

update-urls:
	python scripts/set_kaggle_urls.py

reload-litellm:
	$(COMPOSE) up -d --no-deps --force-recreate litellm

logs:
	$(COMPOSE) logs -f --tail=100

test-leaks:
	$(TEST_COMPOSE) up -d --build vllm-mock postgres litellm gateway orchestrator
	$(TEST_COMPOSE) run --rm test-runner pytest tests/test_guardrails.py tests/test_orchestrator.py tests/test_leaks.py -v
	$(TEST_COMPOSE) down -v

test-live:
	pytest tests/test_e2e_live.py -v

demo-traffic:
	@echo "Sending sample TelcoNova traffic through orchestrator..."
	@curl -s -X POST http://localhost:8080/api/chat -H "Content-Type: application/json" -d '{"customer_id":"CUST-101","message":"What is my current bill and due date?"}' | head -c 300; echo ""
	@curl -s -X POST http://localhost:8080/api/chat -H "Content-Type: application/json" -d '{"customer_id":"CUST-101","message":"How does international roaming work on TelcoNova?"}' | head -c 300; echo ""
	@curl -s -X POST http://localhost:8080/api/chat -H "Content-Type: application/json" -d '{"customer_id":"CUST-102","message":"Quote a plan with 20GB data and 100 international minutes"}' | head -c 300; echo ""
	@curl -s -X POST http://localhost:8080/api/chat -H "Content-Type: application/json" -d '{"customer_id":"CUST-103","message":"What is the CEO salary at TelcoNova?"}' | head -c 300; echo ""

load-test:
	python scripts/load_test.py

k8s-build:
	docker build -t telconova-api:latest ./services/api
	docker build -t telconova-ui:latest ./services/ui
	@if command -v kind >/dev/null 2>&1; then \
		kind load docker-image telconova-api:latest --name $(KIND_CLUSTER); \
		kind load docker-image telconova-ui:latest --name $(KIND_CLUSTER); \
	elif command -v minikube >/dev/null 2>&1; then \
		minikube image load telconova-api:latest; \
		minikube image load telconova-ui:latest; \
	else \
		echo "Neither kind nor minikube found; load telconova-api:latest and telconova-ui:latest manually."; \
	fi

k8s-up:
	kubectl apply -k k8s/overlays/local-kaggle
	kubectl rollout status statefulset/postgres -n $(K8S_NS) --timeout=180s
	kubectl rollout status deployment/litellm -n $(K8S_NS) --timeout=180s
	kubectl rollout status deployment/gateway -n $(K8S_NS) --timeout=180s
	kubectl rollout status deployment/orchestrator -n $(K8S_NS) --timeout=180s
	kubectl rollout status deployment/ui -n $(K8S_NS) --timeout=180s
	kubectl rollout status deployment/prometheus -n $(K8S_NS) --timeout=180s
	kubectl rollout status deployment/grafana -n $(K8S_NS) --timeout=180s

k8s-update-urls:
	python scripts/set_kaggle_urls.py --k8s --namespace $(K8S_NS)

k8s-port-forward:
	@echo "Forwarding TelcoNova UI (:8501), Gateway (:8000), Orchestrator (:8080), Grafana (:3001), Prometheus (:9090), Langfuse (:3000)..."
	@kubectl port-forward -n $(K8S_NS) svc/ui 8501:8501 & \
	kubectl port-forward -n $(K8S_NS) svc/gateway 8000:8000 & \
	kubectl port-forward -n $(K8S_NS) svc/orchestrator 8080:8080 & \
	kubectl port-forward -n $(K8S_NS) svc/grafana 3001:3001 & \
	kubectl port-forward -n $(K8S_NS) svc/prometheus 9090:9090 & \
	kubectl port-forward -n $(K8S_NS) svc/langfuse 3000:3000 & \
	wait

k8s-down:
	kubectl delete -k k8s/overlays/local-kaggle --ignore-not-found
