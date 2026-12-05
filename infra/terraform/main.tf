terraform {
  required_version = ">= 1.10, < 2.0"
  backend "gcs" {}

  required_providers {
    kubernetes = {
      source  = "hashicorp/kubernetes"
      version = "2.38.0"
    }
    google = {
      source  = "hashicorp/google"
      version = "7.13.0"
    }
  }
}

locals {
  project = "corvo-qa"
  region  = "asia-east1"
  name    = "sre-bench-k656"
  labels  = { sre-bench = "true", sre-bench-card = "k656" }
  lanes   = toset(["lane-01", "lane-02"])
  network = "projects/${local.project}/global/networks/${local.name}"
  subnet  = "projects/${local.project}/regions/${local.region}/subnetworks/${local.name}-nodes"
}

provider "google" {
  project = local.project
  region  = local.region
}

resource "google_project_service" "build" {
  service            = "cloudbuild.googleapis.com"
  disable_on_destroy = false
}

resource "google_storage_bucket" "source" {
  name                        = "${local.project}-${local.name}-build-src"
  location                    = local.region
  labels                      = local.labels
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"
  force_destroy               = true

  lifecycle_rule {
    action {
      type = "Delete"
    }
    condition {
      age = 3
    }
  }

  soft_delete_policy {
    retention_duration_seconds = 0
  }
}

resource "google_service_account" "build" {
  account_id   = "${local.name}-build"
  display_name = "K656 Cloud Build runtime"
  description  = "K656 sre-bench=true; dedicated build runtime identity"
}

resource "google_service_account" "submit" {
  account_id   = "${local.name}-submit"
  display_name = "K656 Cloud Build submitter"
  description  = "K656 sre-bench=true; keyless build submission from sre-bench-build"
}

resource "google_project_iam_custom_role" "submit" {
  role_id     = "sreBenchK656Submit"
  title       = "K656 submit and poll build"
  description = "K656 sre-bench=true; create and poll a submitted build"
  permissions = ["cloudbuild.builds.create", "cloudbuild.builds.get"]
  depends_on  = [google_project_service.build]
}

resource "google_project_iam_custom_role" "source" {
  role_id     = "sreBenchK656SourceGet"
  title       = "K656 read staged build source"
  description = "K656 sre-bench=true; fetch an exact source object"
  permissions = ["storage.objects.get"]
}

# The K656 IAM authorization requires additive gcloud bindings. These operations
# preserve existing members and are safe to replay after a partial apply.
resource "terraform_data" "build_iam" {
  triggers_replace = [
    google_storage_bucket.source.name,
    google_service_account.build.email,
    google_service_account.submit.email,
    google_project_iam_custom_role.submit.name,
    google_project_iam_custom_role.source.name,
    filesha256("${path.module}/build-iam.sh"),
  ]

  provisioner "local-exec" {
    command = "bash ./build-iam.sh"
    environment = {
      BUILD_ACCOUNT   = google_service_account.build.email
      SUBMIT_ACCOUNT  = google_service_account.submit.email
      SOURCE_BUCKET   = google_storage_bucket.source.name
      SUBMIT_ROLE     = google_project_iam_custom_role.submit.name
      SOURCE_GET_ROLE = google_project_iam_custom_role.source.name
    }
  }
}

output "build" {
  value = {
    region          = local.region
    source          = "gs://${google_storage_bucket.source.name}/source"
    image_prefix    = "${local.region}-docker.pkg.dev/${local.project}/${local.name}"
    build_account   = google_service_account.build.name
    submit_account  = google_service_account.submit.email
    submit_workload = "sre-bench-build/submit"
  }
}
