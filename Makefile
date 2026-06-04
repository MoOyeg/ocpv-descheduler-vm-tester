# OCP-V Descheduler VM Tester

IMG ?= quay.io/mooyeg/descheduler-test-app:latest
NS  ?= descheduler-vm-tester
ENGINE ?= podman

.PHONY: help
help: ## Show targets
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) | \
	  awk 'BEGIN{FS=":.*?## "}{printf "  \033[36m%-14s\033[0m %s\n",$$1,$$2}'

.PHONY: build
build: ## Build the controller image ($(IMG))
	$(ENGINE) build -t $(IMG) -f Containerfile .

.PHONY: push
push: ## Push the controller image
	$(ENGINE) push $(IMG)

.PHONY: deploy
deploy: ## Apply manifests to the cluster with image $(IMG)
	cd deploy && kustomize edit set image quay.io/mooyeg/descheduler-test-app=$(IMG)
	oc apply -k deploy/
	@echo "Route: https://$$(oc get route descheduler-vm-tester -n $(NS) -o jsonpath='{.spec.host}' 2>/dev/null)"

.PHONY: undeploy
undeploy: ## Remove everything (incl. test VMs)
	-oc delete vmpool,vm -n $(NS) -l app.kubernetes.io/managed-by=descheduler-vm-tester
	oc delete -k deploy/ --ignore-not-found

.PHONY: route
route: ## Print the GUI route URL
	@echo "https://$$(oc get route descheduler-vm-tester -n $(NS) -o jsonpath='{.spec.host}')"

.PHONY: dev
dev: ## Run the controller locally against your current kubeconfig
	cd $(CURDIR) && \
	  CONTROLLER_URL=http://localhost:8080 \
	  TEST_NAMESPACE=$(NS) \
	  uvicorn backend.app:app --reload --port 8080

.PHONY: logs
logs: ## Tail controller logs
	oc logs -n $(NS) deploy/descheduler-vm-tester -f
