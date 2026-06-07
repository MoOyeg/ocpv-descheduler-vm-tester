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

# Deploy/undeploy/route are plain manifest applies, not make targets — see README:
#   oc apply -k deploy/    # deploy (set the image first with `kustomize edit set image` if not using the default)
#   oc delete -k deploy/   # undeploy (delete test VMs/pools first)
#   oc get route descheduler-vm-tester -n $(NS) -o jsonpath='https://{.spec.host}{"\n"}'   # route URL

.PHONY: dev
dev: ## Run the controller locally against your current kubeconfig
	cd $(CURDIR) && \
	  CONTROLLER_URL=http://localhost:8080 \
	  TEST_NAMESPACE=$(NS) \
	  uvicorn backend.app:app --reload --port 8080

.PHONY: logs
logs: ## Tail controller logs
	oc logs -n $(NS) deploy/descheduler-vm-tester -f
