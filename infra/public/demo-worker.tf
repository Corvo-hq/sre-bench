locals {
  demo_worker_name    = "sre-bench-demo-worker"
  demo_worker_enabled = var.expose_demo && !var.demo_catalogue_only
  demo_worker_lanes = local.demo_worker_enabled ? {
    for shop in values(local.shops) : shop.namespace => trimprefix(shop.namespace, "sre-bench-")
  } : {}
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
    api_groups = [""]
    resources  = ["configmaps"]
    resource_names = [
      "sre-bench-lifecycle-status",
      "sre-bench-observations",
    ]
    verbs = ["get"]
  }

  rule {
    api_groups = [""]
    resources  = ["configmaps"]
    resource_names = [
      "sre-bench-fault-control",
      "sre-bench-lifecycle-request",
      "sre-bench-observer-evidence",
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
