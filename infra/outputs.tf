output "service_account_email" {
  description = "Email address of the dedicated War Room agent runtime service account."
  value       = google_service_account.agent.email
}

output "api_key_secret_id" {
  description = "Full resource ID of the Secret Manager secret storing the Gemini API key."
  value       = google_secret_manager_secret.google_api_key.id
}

output "api_key_secret_name" {
  description = "Short secret ID matching SECRET_MANAGER_API_KEY_NAME."
  value       = google_secret_manager_secret.google_api_key.secret_id
}

output "cloud_run_uri" {
  description = "URI of the optional Cloud Run v2 service (null when enable_cloud_run is false)."
  value       = try(google_cloud_run_v2_service.war_room[0].uri, null)
}
