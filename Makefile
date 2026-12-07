# make test                     the Python tests and a syntax check of the shell scripts
# make release VERSION=v1.2.3   dist/printserver-v1.2.3.tar.gz, what the template and updates install from
VERSION ?= dev
NAME := printserver-$(VERSION)
SCRIPTS := deploy/install.sh deploy/lxc-template/printserver-firstboot.sh deploy/files/printserver-status deploy/host/pve-printserver-setup.sh

.PHONY: test release
test:
	python3 -m unittest discover -s tests -v
	for f in $(SCRIPTS); do sh -n $$f || exit 1; done
	bash -n deploy/lxc-template/build-lxc-template.sh

release:
	rm -rf dist/$(NAME) && mkdir -p dist/$(NAME)
	cp -R app deploy README.md dist/$(NAME)/
	find dist/$(NAME) -name __pycache__ -prune -exec rm -rf {} +
	echo "$(VERSION)" > dist/$(NAME)/VERSION
	tar -C dist --owner=0 --group=0 -czf dist/$(NAME).tar.gz $(NAME)
	rm -rf dist/$(NAME)
	@echo dist/$(NAME).tar.gz
