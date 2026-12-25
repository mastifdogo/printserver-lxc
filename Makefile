# make test                     the Python tests and a syntax check of the shell scripts
# make lint                     shellcheck on the shell scripts (CI runs it)
# make release VERSION=v1.2.3   dist/printserver-v1.2.3.tar.gz, what the template and updates install from
VERSION ?= dev
NAME := printserver-$(VERSION)
SCRIPTS := deploy/install.sh deploy/lxc-template/printserver-firstboot.sh deploy/files/printserver-status deploy/files/printserver-tls deploy/files/printserver-motd deploy/caddy-install.sh deploy/host/pve-printserver-setup.sh deploy/pve-template.sh
BASH_SCRIPTS := deploy/lxc-template/build-lxc-template.sh deploy/lxc-template/test-firstboot.sh deploy/lxc-template/ci-install-build-tools.sh

.PHONY: test lint release
test:
	python3 -m unittest discover -s tests -v
	for f in $(SCRIPTS); do sh -n $$f || exit 1; done
	for f in $(BASH_SCRIPTS); do bash -n $$f || exit 1; done

lint:
	shellcheck -S warning $(SCRIPTS) $(BASH_SCRIPTS)

release:
	rm -rf dist/$(NAME) && mkdir -p dist/$(NAME)
	cp -R app deploy README.md dist/$(NAME)/
	find dist/$(NAME) -name __pycache__ -prune -exec rm -rf {} +
	echo "$(VERSION)" > dist/$(NAME)/VERSION
	tar -C dist --owner=0 --group=0 -czf dist/$(NAME).tar.gz $(NAME)
	rm -rf dist/$(NAME)
	@echo dist/$(NAME).tar.gz
