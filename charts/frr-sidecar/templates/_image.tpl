{{/*
frr-sidecar default container image.

The tag on the line below is the frr-sidecar release version; the release job
rewrites it, together with the Chart.yaml versions, through the marker comment.
Do not edit the tag by hand, and DO NOT split the image line: the semver tag
and the marker comment's opening MUST stay on one line (no space before it: the
default image must render without trailing whitespace), or the release job fails.
*/}}
{{- define "frr-sidecar.defaultImage" -}}
ghcr.io/garuda-tunnel/garuda-frr-sidecar:0.3.10{{/* # x-release-version
*/}}
{{- end -}}
