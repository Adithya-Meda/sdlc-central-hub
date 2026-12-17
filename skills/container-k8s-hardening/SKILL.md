---
name: container-k8s-hardening
description: Enforce immutable SHA256 container images, numeric non-root users, and Restricted Kubernetes securityContext on Dockerfiles and manifests.
---

# Container & Kubernetes Hardening Standard

1. Pin base images by immutable `@sha256:...` digest; never use `:latest`.
2. Run processes under numeric non-root `USER` (never `root` or `0`).
3. Never embed secrets in `ARG`, `ENV`, or `COPY`, nor use `ADD https://` or `curl | sh`.
4. Maintain `readOnlyRootFilesystem: true`, `allowPrivilegeEscalation: false`, `capabilities.drop: ["ALL"]`, `seccompProfile: RuntimeDefault`, probes, and resource limits in Kubernetes manifests.
