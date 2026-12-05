variable "expose_demo" {
  type        = bool
  default     = false
  description = "Deploy the demo and add its Access applications and per-host Tunnel routes."
  validation {
    condition     = !var.expose_demo || (var.deploy_connector && var.demo_image != null)
    error_message = "The demo requires the connector and a pinned demo image."
  }
}

variable "publish_demo" {
  type        = bool
  default     = false
  description = "Add demo DNS after the origins and Access policies pass preflight."
  validation {
    condition     = !var.publish_demo || (var.expose_demo && var.publish_dns)
    error_message = "Deploy the demo and enable DNS before publishing demo hostnames."
  }
}

variable "demo_catalogue_only" {
  type        = bool
  default     = false
  description = "Publish just the case console, with lane operations disabled while the benchmark coordinator is unavailable."
}

variable "full_signoz" {
  type        = bool
  default     = false
  description = "Serve the native SigNoz UI during demo windows. Disable observability exposure for formal runs."
  validation {
    condition     = !var.full_signoz || var.expose_observability
    error_message = "Full SigNoz requires the verified observability route."
  }
}

variable "demo_image" {
  type        = string
  default     = null
  description = "Digest of the demo image in the existing K656 Artifact Registry."
  validation {
    condition     = var.demo_image == null || can(regex("^asia-east1-docker\\.pkg\\.dev/corvo-qa/sre-bench-k656/demo-console@sha256:[0-9a-f]{64}$", var.demo_image))
    error_message = "Use a digest-pinned demo-console image from the K656 registry."
  }
}

locals {
  demo = merge(local.labels, { "sre-bench-app" = "demo-console" })
  # Only operations which can execute without a harness write lease need a direct lane origin.
  demo_services = jsondecode(file("${path.module}/../demo/services.json"))
  demo_hosts = var.expose_demo ? {
    for app in concat(["demo"], keys(local.demo_services)) : app => "bench-${app}.corvoai.io"
    if !var.demo_catalogue_only || app == "demo"
  } : {}
  demo_host = "demo-console.${local.namespace}.svc.cluster.local"
  demo_link_hosts = merge(
    local.demo_hosts,
    { for name, host in var.hostnames : name => host if contains(["shop_1", "shop_2"], name) || (var.expose_observability && contains(["signoz", "prometheus"], name)) }
  )
  demo_service_selectors = {
    quote    = "sre-bench-quote-proxy"
    shipping = "sre-bench-shipping-proxy"
  }
  demo_network = merge(
    { for target in flatten([
      for _, lane in local.shops : [
        for name, spec in local.demo_services : {
          key       = "${name}-${lane.namespace}"
          namespace = lane.namespace
          pods      = name == "quote" ? { "sre-bench-app" = name } : { "opentelemetry.io/name" = name }
          port      = spec.port
          caller    = local.demo
        } if var.publish_demo && !var.demo_catalogue_only && !try(spec.requiresLease, false)
      ]
    ]) : target.key => target },
    { for target in flatten([
      for _, lane in local.shops : [
        for name, app in local.demo_service_selectors : {
          key       = "${name}-proxy-${lane.namespace}"
          namespace = lane.namespace
          pods      = { app = app }
          port      = local.demo_services[name].port
          caller    = local.demo
        } if var.publish_demo && !var.demo_catalogue_only
      ]
    ]) : target.key => target }
  )
}

resource "kubernetes_deployment_v1" "demo" {
  count = var.expose_demo ? 1 : 0

  metadata {
    name      = "demo-console"
    namespace = kubernetes_namespace_v1.public.metadata[0].name
    labels    = local.demo
  }

  spec {
    replicas = 1
    strategy {
      type = "Recreate"
    }
    selector {
      match_labels = local.demo
    }
    template {
      metadata {
        labels = local.demo
      }
      spec {
        automount_service_account_token = false
        node_selector                   = local.node_selector
        toleration {
          key    = "sre-bench-role"
          value  = "observability"
          effect = "NoSchedule"
        }
        security_context {
          run_as_non_root = true
          run_as_user     = 65532
          seccomp_profile {
            type = "RuntimeDefault"
          }
        }
        container {
          name  = "console"
          image = var.demo_image
          security_context {
            allow_privilege_escalation = false
            read_only_root_filesystem  = true
            run_as_non_root            = true
            capabilities {
              drop = ["ALL"]
            }
          }
          resources {
            requests = { cpu = "50m", memory = "64Mi" }
            limits   = { cpu = "200m", memory = "160Mi" }
          }
          readiness_probe {
            http_get {
              path = "/ready"
              port = 8090
            }
          }
          env {
            name  = "DEMO_HOSTS"
            value = jsonencode({ for key, host in local.demo_hosts : host => key })
          }
          env {
            name  = "DEMO_CATALOGUE_ONLY"
            value = tostring(var.demo_catalogue_only)
          }
          env {
            name  = "DEMO_LINKS"
            value = jsonencode({ for key, host in local.demo_link_hosts : key => "https://${host}/" })
          }
          env {
            name  = "ACCESS_ISSUER"
            value = "https://${var.access_team}.cloudflareaccess.com"
          }
          env {
            name  = "ACCESS_AUDIENCES"
            value = jsonencode({ for key, host in local.demo_hosts : key => cloudflare_zero_trust_access_application.public[key].aud })
          }
          volume_mount {
            name       = "cases"
            mount_path = "/catalogue"
            read_only  = true
          }
          dynamic "volume_mount" {
            for_each = var.demo_catalogue_only ? [] : [1]
            content {
              name       = "bridge"
              mount_path = "/bridge"
              read_only  = true
            }
          }
        }
        volume {
          name = "cases"
          secret {
            secret_name = "demo-catalogue"
            optional    = true
          }
        }
        dynamic "volume" {
          for_each = var.demo_catalogue_only ? [] : [1]
          content {
            name = "bridge"
            secret {
              secret_name = "demo-bridge"
              optional    = true
            }
          }
        }
      }
    }
  }
  depends_on = [kubernetes_network_policy_v1.demo_ingress, kubernetes_network_policy_v1.outbound, kubernetes_network_policy_v1.private_origins]
}

resource "kubernetes_service_v1" "demo" {
  count = var.expose_demo ? 1 : 0
  metadata {
    name        = "demo-console"
    namespace   = kubernetes_namespace_v1.public.metadata[0].name
    labels      = local.demo
    annotations = { "cloud.google.com/neg" = jsonencode({ ingress = false }) }
  }
  spec {
    type     = "ClusterIP"
    selector = local.demo
    port {
      port = 8090
    }
  }
}

resource "kubernetes_network_policy_v1" "demo_ingress" {
  count = var.expose_demo ? 1 : 0
  metadata {
    name      = "demo-console-ingress"
    namespace = kubernetes_namespace_v1.public.metadata[0].name
    labels    = local.labels
  }
  spec {
    policy_types = ["Ingress"]
    pod_selector {
      match_labels = local.demo
    }
    ingress {
      from {
        pod_selector {
          match_labels = local.connector
        }
      }
      ports {
        port     = 8090
        protocol = "TCP"
      }
    }
  }
}
