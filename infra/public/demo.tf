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

variable "expose_demo_api" {
  type        = bool
  default     = false
  description = "Publish the individual API tools only during a harness-approved quiet window."
  validation {
    condition     = !var.expose_demo_api || (var.expose_demo && !var.demo_catalogue_only)
    error_message = "The API tools require the active demo and a harness-approved quiet window."
  }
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
    for app in concat(["demo"], var.public_browsing ? ["demo-control"] : [], var.expose_demo_api ? keys(local.demo_services) : []) : app => "bench-${app}.corvoai.io"
  } : {}
  demo_access_hosts = {
    for app, host in local.demo_hosts : app => host if !contains(local.anonymous_hosts, app)
  }
  demo_host = "demo-console.${local.namespace}.svc.cluster.local"
  demo_link_hosts = merge(
    local.demo_hosts,
    { for name, host in var.hostnames : name => host if contains(["cases", "shop_1", "shop_2"], name) || (var.expose_observability && contains(["signoz", "prometheus"], name)) }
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
        } if var.publish_demo && var.expose_demo_api && !try(spec.requiresLease, false)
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
        } if var.publish_demo && var.expose_demo_api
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
        automount_service_account_token  = false
        service_account_name             = local.demo_worker_enabled ? kubernetes_service_account_v1.demo_worker[0].metadata[0].name : null
        termination_grace_period_seconds = local.demo_worker_enabled ? 1500 : 30
        node_selector                    = local.node_selector
        toleration {
          key    = "sre-bench-role"
          value  = "observability"
          effect = "NoSchedule"
        }
        security_context {
          run_as_non_root = true
          run_as_user     = 65532
          fs_group        = local.demo_worker_enabled ? 65532 : null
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
            value = jsonencode({ for key, host in local.demo_access_hosts : host => (key == "demo-control" ? "demo" : key) })
          }
          env {
            name  = "DEMO_PUBLIC_HOST"
            value = var.public_browsing ? local.demo_hosts["demo"] : ""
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
            value = jsonencode({ for key, host in local.demo_access_hosts : host => cloudflare_zero_trust_access_application.public[key].aud })
          }
          volume_mount {
            name       = "cases"
            mount_path = "/catalogue"
            read_only  = true
          }
          dynamic "volume_mount" {
            for_each = var.public_browsing ? [1] : []
            content {
              name       = "public-results"
              mount_path = "/public-results"
              read_only  = true
            }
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
        dynamic "container" {
          for_each = local.demo_worker_enabled ? [var.demo_worker_release] : []
          content {
            name  = "worker"
            image = container.value.image
            args = [
              "--journal", "/journal/demo-recovery.sqlite",
              "--kubeconfig", "/worker-config/kubeconfig",
              "--bridge-key", "/bridge/key",
              "--expect-harness-commit", container.value.harness_commit,
              "--lane-lease-uids", jsonencode(container.value.lane_lease_uids),
              "--r06-image", container.value.r06_image,
            ]
            security_context {
              allow_privilege_escalation = false
              read_only_root_filesystem  = true
              run_as_non_root            = true
              capabilities {
                drop = ["ALL"]
              }
            }
            resources {
              requests = { cpu = "30m", memory = "96Mi" }
              limits   = { cpu = "500m", memory = "256Mi" }
            }
            env {
              name  = "HOME"
              value = "/tmp"
            }
            volume_mount {
              name       = "bridge"
              mount_path = "/bridge"
              read_only  = true
            }
            volume_mount {
              name       = "worker-auth"
              mount_path = "/worker-auth"
              read_only  = true
            }
            volume_mount {
              name       = "worker-config"
              mount_path = "/worker-config"
              read_only  = true
            }
            volume_mount {
              name       = "journal"
              mount_path = "/journal"
            }
            volume_mount {
              name       = "recovery"
              mount_path = "/recovery"
              read_only  = true
            }
            volume_mount {
              name       = "worker-tmp"
              mount_path = "/tmp"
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
          for_each = var.public_browsing ? [1] : []
          content {
            name = "public-results"
            config_map {
              name = kubernetes_config_map_v1.proxy[0].metadata[0].name
              items {
                key  = "product-results.json"
                path = "product-results.json"
              }
            }
          }
        }
        dynamic "volume" {
          for_each = local.demo_worker_enabled ? [1] : []
          content {
            name = "bridge"
            secret {
              secret_name = "demo-bridge"
            }
          }
        }
        dynamic "volume" {
          for_each = local.demo_worker_enabled ? [1] : []
          content {
            name = "worker-auth"
            projected {
              sources {
                service_account_token {
                  path               = "token"
                  expiration_seconds = 3600
                }
              }
              sources {
                config_map {
                  name = "kube-root-ca.crt"
                  items {
                    key  = "ca.crt"
                    path = "ca.crt"
                  }
                }
              }
            }
          }
        }
        dynamic "volume" {
          for_each = local.demo_worker_enabled ? [1] : []
          content {
            name = "worker-config"
            config_map {
              name = kubernetes_config_map_v1.demo_kubeconfig[0].metadata[0].name
            }
          }
        }
        dynamic "volume" {
          for_each = local.demo_worker_enabled ? [1] : []
          content {
            name = "journal"
            persistent_volume_claim {
              claim_name = kubernetes_persistent_volume_claim_v1.demo_journal[0].metadata[0].name
            }
          }
        }
        dynamic "volume" {
          for_each = local.demo_worker_enabled ? [1] : []
          content {
            name = "recovery"
            config_map {
              name = kubernetes_config_map_v1.demo_recovery[0].metadata[0].name
            }
          }
        }
        dynamic "volume" {
          for_each = local.demo_worker_enabled ? [1] : []
          content {
            name = "worker-tmp"
            empty_dir {
              medium     = "Memory"
              size_limit = "32Mi"
            }
          }
        }
      }
    }
  }
  depends_on = [
    kubernetes_network_policy_v1.demo_ingress,
    kubernetes_network_policy_v1.outbound,
    kubernetes_network_policy_v1.private_origins,
    kubernetes_network_policy_v1.demo_api,
    kubernetes_role_binding_v1.demo_budget_reader,
    kubernetes_role_binding_v1.demo_worker,
  ]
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
