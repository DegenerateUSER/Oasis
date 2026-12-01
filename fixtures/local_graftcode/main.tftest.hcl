run "require_two_resources" {
  command = plan

  assert {
    condition     = length(terraform_data.example) == 2
    error_message = "the plan must include exactly two resources"
  }
}
