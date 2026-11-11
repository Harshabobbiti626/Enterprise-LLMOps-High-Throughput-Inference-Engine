variable "aws_region" {
  description = "Primary AWS region for EKS, Karpenter GPU Spot pools, and S3 model registry."
  type        = string
  default     = "us-east-1"
}

variable "cluster_name" {
  description = "EKS cluster name."
  type        = string
  default     = "enterprise-llmops-eks"
}

variable "cluster_version" {
  description = "Kubernetes control plane version (>=1.28 required for Langfuse v3 ClickHouse operator)."
  type        = string
  default     = "1.31"
}

variable "environment" {
  description = "Deployment environment label."
  type        = string
  default     = "prod"
}

variable "vpc_cidr" {
  description = "VPC CIDR block."
  type        = string
  default     = "10.40.0.0/16"
}

variable "model_bucket_name" {
  description = "Globally unique S3 bucket name storing Safetensors weights for runai_streamer."
  type        = string
  default     = "enterprise-llm-models-prod"
}

variable "karpenter_version" {
  description = "Karpenter Helm chart version."
  type        = string
  default     = "1.0.8"
}

