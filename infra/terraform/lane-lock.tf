variable "harness_lease_writer" {
  type = object({
    kind      = string
    name      = string
    namespace = optional(string)
  })
  default     = null
  description = "Kubernetes subject used by the formal K656 scheduler after the lease-v1 cutover."
  validation {
    condition = var.harness_lease_writer == null ? true : (
      trimspace(var.harness_lease_writer.name) != "" && (
        (var.harness_lease_writer.kind == "User" && var.harness_lease_writer.namespace == null) ||
        (var.harness_lease_writer.kind == "ServiceAccount" && try(trimspace(var.harness_lease_writer.namespace) != "", false))
      )
    )
    error_message = "Supply the scheduler's exact Kubernetes User or namespaced ServiceAccount."
  }
}

resource "kubernetes_manifest" "lane_run_lock" {
  for_each = local.lanes

  manifest = {
    apiVersion = "coordination.k8s.io/v1"
    kind       = "Lease"
    metadata = {
      name      = "sre-bench-run-lock"
      namespace = "sre-bench-${each.key}"
      labels    = merge(local.labels, { "sre-bench-lane" = each.key })
    }
  }
  # Runtime writers own spec. Terraform only creates the resource and owns its labels.
  computed_fields = ["metadata.annotations", "metadata.labels", "spec"]
}

resource "kubernetes_role_v1" "harness_lane_lock" {
  for_each = var.harness_lease_writer == null ? toset([]) : local.lanes

  metadata {
    name      = "sre-bench-harness-run-lock"
    namespace = kubernetes_manifest.lane_run_lock[each.key].manifest.metadata.namespace
    labels    = merge(local.labels, { "sre-bench-lane" = each.key })
  }
  rule {
    api_groups     = ["coordination.k8s.io"]
    resources      = ["leases"]
    resource_names = ["sre-bench-run-lock"]
    verbs          = ["get", "update"]
  }
}

resource "kubernetes_role_binding_v1" "harness_lane_lock" {
  for_each = kubernetes_role_v1.harness_lane_lock

  metadata {
    name      = each.value.metadata[0].name
    namespace = each.value.metadata[0].namespace
    labels    = each.value.metadata[0].labels
  }
  role_ref {
    api_group = "rbac.authorization.k8s.io"
    kind      = "Role"
    name      = each.value.metadata[0].name
  }
  subject {
    api_group = var.harness_lease_writer.kind == "ServiceAccount" ? "" : "rbac.authorization.k8s.io"
    kind      = var.harness_lease_writer.kind
    name      = var.harness_lease_writer.name
    namespace = var.harness_lease_writer.namespace
  }
}
