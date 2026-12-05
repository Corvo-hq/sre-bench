variable "demo_worker_release" {
  type = object({
    image          = string
    harness_commit = string
    r06_image      = string
    lane_lease_uids = object({
      lane-01 = string
      lane-02 = string
    })
  })
  default     = null
  description = "Pin the reviewed lease-v1 harness commit, worker image, and R06 observer image for lane operations."
  validation {
    condition = var.demo_worker_release == null ? !var.expose_demo || var.demo_catalogue_only : alltrue([
      can(regex("^asia-east1-docker\\.pkg\\.dev/corvo-qa/sre-bench-k656/demo-worker@sha256:[0-9a-f]{64}$", var.demo_worker_release.image)),
      can(regex("^[0-9a-f]{40}$", var.demo_worker_release.harness_commit)),
      var.demo_worker_release.lane_lease_uids.lane-01 != var.demo_worker_release.lane_lease_uids.lane-02,
      alltrue([for uid in values(var.demo_worker_release.lane_lease_uids) :
        can(regex("^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", uid))
      ]),
      can(regex("^asia-east1-docker\\.pkg\\.dev/corvo-qa/sre-bench-k656/catalog-cpu-observer@sha256:[0-9a-f]{64}$", var.demo_worker_release.r06_image)),
    ])
    error_message = "Lane operations require the harness SHA, provisioned Lease UIDs and digest-pinned K656 worker and R06 images."
  }
}

variable "demo_budget_publisher" {
  type        = string
  default     = null
  description = "Kubernetes User confirmed by kubectl auth whoami for the formal K656 budget publisher."
  validation {
    condition = var.demo_budget_publisher == null ? !var.expose_demo || var.demo_catalogue_only : (
      var.expose_demo && can(regex("^[^@\\s]+@corvoai\\.io$", var.demo_budget_publisher))
    )
    error_message = "Active demo requires the exact corvoai.io user for the budget publisher."
  }
}

locals {
  demo_worker_name    = "sre-bench-demo-worker"
  demo_worker_enabled = var.expose_demo && !var.demo_catalogue_only
  demo_budget_name    = "sre-bench-demo-budget"
  demo_worker_lanes = local.demo_worker_enabled ? {
    for shop in values(local.shops) : shop.namespace => trimprefix(shop.namespace, "sre-bench-")
  } : {}
}

resource "kubernetes_config_map_v1" "demo_budget" {
  count = var.demo_budget_publisher == null ? 0 : 1

  metadata {
    name      = local.demo_budget_name
    namespace = kubernetes_namespace_v1.public.metadata[0].name
    labels    = local.labels
  }
  # The scheduler owns the projection. An empty map refuses new injections.
  lifecycle {
    ignore_changes = [data]
  }
}

resource "kubernetes_role_v1" "demo_budget_publisher" {
  count = length(kubernetes_config_map_v1.demo_budget)

  metadata {
    name      = "sre-bench-demo-budget-publisher"
    namespace = kubernetes_config_map_v1.demo_budget[0].metadata[0].namespace
    labels    = local.labels
  }
  rule {
    api_groups     = [""]
    resources      = ["configmaps"]
    resource_names = [local.demo_budget_name]
    verbs          = ["get", "update"]
  }
}

resource "kubernetes_role_binding_v1" "demo_budget_publisher" {
  count = length(kubernetes_role_v1.demo_budget_publisher)

  metadata {
    name      = kubernetes_role_v1.demo_budget_publisher[0].metadata[0].name
    namespace = kubernetes_role_v1.demo_budget_publisher[0].metadata[0].namespace
    labels    = local.labels
  }
  role_ref {
    api_group = "rbac.authorization.k8s.io"
    kind      = "Role"
    name      = kubernetes_role_v1.demo_budget_publisher[0].metadata[0].name
  }
  subject {
    api_group = "rbac.authorization.k8s.io"
    kind      = "User"
    name      = var.demo_budget_publisher
  }
}

resource "kubernetes_role_v1" "demo_budget_reader" {
  count = local.demo_worker_enabled ? 1 : 0

  metadata {
    name      = "sre-bench-demo-budget-reader"
    namespace = kubernetes_config_map_v1.demo_budget[0].metadata[0].namespace
    labels    = local.labels
  }
  rule {
    api_groups     = [""]
    resources      = ["configmaps"]
    resource_names = [local.demo_budget_name]
    verbs          = ["get"]
  }
}

resource "kubernetes_role_binding_v1" "demo_budget_reader" {
  count = length(kubernetes_role_v1.demo_budget_reader)

  metadata {
    name      = kubernetes_role_v1.demo_budget_reader[0].metadata[0].name
    namespace = kubernetes_role_v1.demo_budget_reader[0].metadata[0].namespace
    labels    = local.labels
  }
  role_ref {
    api_group = "rbac.authorization.k8s.io"
    kind      = "Role"
    name      = kubernetes_role_v1.demo_budget_reader[0].metadata[0].name
  }
  subject {
    kind      = "ServiceAccount"
    name      = kubernetes_service_account_v1.demo_worker[0].metadata[0].name
    namespace = kubernetes_service_account_v1.demo_worker[0].metadata[0].namespace
  }
}

data "kubernetes_service_v1" "demo_api" {
  count = local.demo_worker_enabled ? 1 : 0

  metadata {
    name      = "kubernetes"
    namespace = "default"
  }
}

data "kubernetes_resources" "demo_api_endpoints" {
  count = local.demo_worker_enabled ? 1 : 0

  api_version    = "discovery.k8s.io/v1"
  kind           = "EndpointSlice"
  namespace      = "default"
  label_selector = "kubernetes.io/service-name=kubernetes"
}

resource "kubernetes_network_policy_v1" "demo_api" {
  count = local.demo_worker_enabled ? 1 : 0

  metadata {
    name      = "demo-worker-kubernetes-egress"
    namespace = kubernetes_namespace_v1.public.metadata[0].name
    labels    = local.labels
  }
  spec {
    # NetworkPolicy applies to the shared Pod. Only its worker mounts API credentials.
    pod_selector {
      match_labels = local.demo
    }
    policy_types = ["Egress"]
    egress {
      dynamic "to" {
        for_each = toset(concat(
          [data.kubernetes_service_v1.demo_api[0].spec[0].cluster_ip],
          flatten([for slice in data.kubernetes_resources.demo_api_endpoints[0].objects :
          [for endpoint in slice.endpoints : endpoint.addresses] if slice.addressType == "IPv4"]),
        ))
        content {
          ip_block {
            cidr = "${to.value}/32"
          }
        }
      }
      ports {
        port     = 443
        protocol = "TCP"
      }
    }
  }
}

resource "kubernetes_config_map_v1" "demo_kubeconfig" {
  count = local.demo_worker_enabled ? 1 : 0

  metadata {
    name      = "demo-worker-kubeconfig"
    namespace = kubernetes_namespace_v1.public.metadata[0].name
    labels    = local.labels
  }
  data = {
    kubeconfig = yamlencode({
      apiVersion = "v1"
      kind       = "Config"
      clusters = [{ name = var.kube_context, cluster = {
        server                  = "https://kubernetes.default.svc"
        "certificate-authority" = "/worker-auth/ca.crt"
      } }]
      contexts = [{ name = var.kube_context, context = { cluster = var.kube_context, user = "worker" } }]
      users    = [{ name = "worker", user = { tokenFile = "/worker-auth/token" } }]
    })
  }
}

resource "kubernetes_config_map_v1" "demo_recovery" {
  count = var.demo_worker_release != null ? 1 : 0

  metadata {
    name      = "sre-bench-demo-recovery"
    namespace = kubernetes_namespace_v1.public.metadata[0].name
    labels    = local.labels
  }
  # Maintenance staff record a one-run handoff after verifying the old writer stopped.
  lifecycle {
    ignore_changes = [data]
  }
}

resource "kubernetes_persistent_volume_claim_v1" "demo_journal" {
  # Retain recovery data when switching a deployed demo back to catalogue mode.
  count = var.demo_worker_release != null ? 1 : 0

  metadata {
    name      = "demo-worker-journal"
    namespace = kubernetes_namespace_v1.public.metadata[0].name
    labels    = local.labels
  }
  spec {
    access_modes       = ["ReadWriteOncePod"]
    storage_class_name = "sre-bench-pd"
    resources {
      requests = { storage = "5Gi" }
    }
  }
  wait_until_bound = false
}

resource "kubernetes_service_account_v1" "demo_worker" {
  count = local.demo_worker_enabled ? 1 : 0

  metadata {
    name      = local.demo_worker_name
    namespace = kubernetes_namespace_v1.public.metadata[0].name
    labels    = local.labels
  }
  automount_service_account_token = false
}

resource "kubernetes_role_v1" "demo_worker" {
  for_each = local.demo_worker_lanes

  metadata {
    name      = local.demo_worker_name
    namespace = each.key
    labels    = merge(local.labels, { "sre-bench-lane" = each.value })
  }

  rule {
    api_groups     = ["coordination.k8s.io"]
    resources      = ["leases"]
    resource_names = ["sre-bench-run-lock"]
    verbs          = ["get", "update"]
  }

  rule {
    api_groups = [""]
    resources  = ["configmaps"]
    resource_names = [
      "sre-bench-lifecycle-status",
      "sre-bench-observations",
      "sre-bench-observer-evidence",
    ]
    verbs = ["get"]
  }

  rule {
    api_groups = [""]
    resources  = ["configmaps"]
    resource_names = [
      "sre-bench-fault-control",
      "sre-bench-lifecycle-request",
    ]
    verbs = ["get", "update"]
  }

  rule {
    api_groups = ["apps"]
    resources  = ["deployments"]
    resource_names = [
      "astronomy-db",
      "cart",
      "payment-mock",
      "shipping",
      "sre-bench-harness-observer",
      "sre-bench-payment-hop-proxy",
      "sre-bench-payment-proxy",
      "sre-bench-publisher",
      "sre-bench-quote-proxy",
      "sre-bench-shipping-proxy",
      "valkey-cart",
    ]
    verbs = ["get"]
  }

  # kubectl rollout status uses a metadata.name selector on list and watch.
  rule {
    api_groups     = ["apps"]
    resources      = ["deployments"]
    resource_names = ["accounting", "checkout", "kafka", "product-catalog"]
    verbs          = ["get", "list", "watch"]
  }

  rule {
    api_groups     = ["apps"]
    resources      = ["deployments"]
    resource_names = ["accounting", "checkout", "product-catalog"]
    verbs          = ["patch"]
  }

  # Deployment-based exec and logs locate the current Pod by label selector.
  rule {
    api_groups = [""]
    resources  = ["pods"]
    verbs      = ["list", "watch"]
  }

  rule {
    api_groups = [""]
    resources  = ["pods/log"]
    verbs      = ["get"]
  }

  rule {
    api_groups = [""]
    resources  = ["pods/exec"]
    verbs      = ["create", "get"]
  }
}

resource "kubernetes_role_binding_v1" "demo_worker" {
  for_each = kubernetes_role_v1.demo_worker

  metadata {
    name      = each.value.metadata[0].name
    namespace = each.key
    labels    = each.value.metadata[0].labels
  }

  role_ref {
    api_group = "rbac.authorization.k8s.io"
    kind      = "Role"
    name      = each.value.metadata[0].name
  }

  subject {
    kind      = "ServiceAccount"
    name      = kubernetes_service_account_v1.demo_worker[0].metadata[0].name
    namespace = kubernetes_service_account_v1.demo_worker[0].metadata[0].namespace
  }
}
