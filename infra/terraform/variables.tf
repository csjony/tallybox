variable "name" {
  description = "Prefix for every resource name."
  type        = string
  default     = "tallybox"
}

variable "region" {
  description = "AWS region. Claude in Amazon Bedrock must be available there."
  type        = string
  default     = "eu-west-1"
}

variable "bedrock_model" {
  description = "Model that reads receipts (Claude in Amazon Bedrock model ID)."
  type        = string
  default     = "anthropic.claude-opus-5-5"
}

variable "bedrock_fallback_model" {
  description = "Model the client retries with if the first one declines."
  type        = string
  default     = "anthropic.claude-opus-4-8"
}

variable "alert_email" {
  description = "Where alarms are sent. Leave empty for no e-mail subscription."
  type        = string
  default     = ""
}

variable "lambda_package" {
  description = "Zip built by scripts/package.sh."
  type        = string
  default     = "../../dist/lambda.zip"
}

variable "worker_wheel" {
  description = "Wheel built by scripts/package.sh, installed on the import workers."
  type        = string
  default     = "../../dist/tallybox-0.1.0-py3-none-any.whl"
}

variable "worker_instance_types" {
  description = "Instance types for the import workers, cheapest first (Graviton)."
  type        = list(string)
  default     = ["t4g.small", "t4g.medium"]
}

variable "worker_max_instances" {
  type    = number
  default = 3
}

variable "extract_concurrency" {
  description = "Most receipts read at once, to stay inside the Bedrock quota."
  type        = number
  default     = 10
}

variable "allowed_origins" {
  description = "Web origins allowed to call the API and upload to the bucket."
  type        = list(string)
  default     = ["http://localhost:5173"]
}

variable "open_sign_up" {
  description = "Let anyone create an account. Off: accounts are made in Cognito by an administrator."
  type        = bool
  default     = false
}
