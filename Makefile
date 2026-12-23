# claudezilla-go
#   make            build bin/claudezilla-host and bin/claudezilla-mcp
#   make test       Go tests, then the extension's and the black-box MCP tests (node --test)
#   make xpi        reproducible unsigned XPI in dist/
#   make sign       have Mozilla sign it (unlisted); needs AMO_JWT_ISSUER and AMO_JWT_SECRET
#   make dist       static binaries for Linux, macOS and Windows in dist/<os>-<arch>/
#   make release    tests, signed XPI (signed only once per version), then release archives
#                   and SHA256SUMS in dist/release/<ver>/ from the committed tree (scripts/release.py)

GOFLAGS_BUILD := -trimpath -ldflags "-s -w"
PLATFORMS := linux/amd64 linux/arm64 darwin/amd64 darwin/arm64 windows/amd64
EXT_ID := $(shell sed -n 's/.*"id": *"\([^"]*\)".*/\1/p' extension/manifest.json)
VERSION := $(shell sed -n 's/.*"version": *"\([^"]*\)".*/\1/p' extension/manifest.json | head -1)
SIGNED_XPI := dist/$(EXT_ID)-$(VERSION).signed.xpi

.PHONY: build test xpi sign dist release clean
build:
	CGO_ENABLED=0 go build $(GOFLAGS_BUILD) -o bin/ ./cmd/...

test: build
	go vet ./...
	go test ./...
	node --test

xpi:
	python3 -I scripts/build-xpi.py

sign: xpi
	python3 -I scripts/sign-xpi.py dist/$(EXT_ID)-$(VERSION).unsigned.xpi

dist:
	@for p in $(PLATFORMS); do \
	  os=$${p%/*}; arch=$${p#*/}; \
	  echo "$$os/$$arch"; \
	  CGO_ENABLED=0 GOOS=$$os GOARCH=$$arch go build $(GOFLAGS_BUILD) -o dist/$$os-$$arch/ ./cmd/... || exit 1; \
	done

# Mozilla signs each version only once, so an existing signed XPI is reused;
# release.py checks that it matches the committed extension/.
release: test
	@test -f $(SIGNED_XPI) || $(MAKE) sign
	python3 -I scripts/release.py build --signed-xpi $(SIGNED_XPI)

clean:
	go clean
	rm -rf ./bin ./dist
