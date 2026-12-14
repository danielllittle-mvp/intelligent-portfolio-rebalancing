variable "project" {
  type    = string
  default = "fi-rebalancing-copilot"
}

variable "region" {
  type    = string
  default = "us-west-2"
}

variable "callback_urls" {
  type    = list(string)
  default = ["http://localhost:8000/callback"]
}

variable "image_tag" {
  description = "Container image tag pushed to ECR by CI"
  type        = string
  default     = "latest"
}

variable "desired_count" {
  description = "Set to 0 to stop the services between sessions without destroying the stack"
  type        = number
  default     = 1
}

variable "model_instance_type" {
  type    = string
  default = "t3.xlarge"
}

variable "local_model" {
  description = "Ollama model tag for the local route"
  type        = string
  default     = "qwen2.5:7b-instruct"
}

variable "bedrock_model_arns" {
  description = "Bedrock foundation-model and inference-profile ARNs the task may invoke"
  type        = list(string)
}

variable "allowed_cidrs" {
  description = "CIDR blocks allowed to reach the load balancer (your IP for a private demo)"
  type        = list(string)
}

variable "external_model" {
  description = "LiteLLM model string for the external route, for example bedrock/<model or inference profile ID enabled in your account>"
  type        = string
}
