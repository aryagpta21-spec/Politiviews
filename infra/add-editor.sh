#!/bin/bash
# Manage PolitiViews editors (phase 2). Run in AWS CloudShell from the repository folder:
#   infra/add-editor.sh production you@example.com            invite an editor (Cognito emails a temporary password)
#   infra/add-editor.sh production you@example.com --remove   remove an editor
#   infra/add-editor.sh production --list                     list editors
# Use "staging" instead of "production" for the staging site, which has its own editors.
set -euo pipefail
site="${1:-}"; who="${2:-}"; what="${3:-add}"
case "$site" in staging|production) ;; *) sed -n '2,7p' "$0"; exit 1 ;; esac
[ -n "$who" ] || { sed -n '2,7p' "$0"; exit 1; }
export AWS_REGION="${AWS_REGION:-us-east-1}"
stack="PolitiViews-${site^}"
pool=$(aws cloudformation describe-stacks --stack-name "$stack" \
         --query "Stacks[0].Outputs[?OutputKey=='EditorsUserPoolId'].OutputValue" --output text)
[ -n "$pool" ] && [ "$pool" != None ] || { echo "No editor sign-in for $site yet. Run 'npx aws-cdk@2 deploy --all' in infra/ first."; exit 1; }

if [ "$who" = "--list" ]; then
  # shellcheck disable=SC2016  # backticks are JMESPath literals, not shell
  aws cognito-idp list-users --user-pool-id "$pool" \
    --query 'Users[].[Attributes[?Name==`email`]|[0].Value, UserStatus, Enabled]' --output table
  exit 0
fi
case "$who" in *@*.*) ;; *) echo "That doesn't look like an email address: $who"; exit 1 ;; esac

if [ "$what" = "--remove" ]; then
  aws cognito-idp admin-user-global-sign-out --user-pool-id "$pool" --username "$who" || true
  aws cognito-idp admin-delete-user --user-pool-id "$pool" --username "$who"
  echo "Removed $who from the $site editors. Any open session ends within an hour."
  exit 0
fi

aws cognito-idp admin-create-user --user-pool-id "$pool" --username "$who" \
  --user-attributes Name=email,Value="$who" Name=email_verified,Value=true \
  --desired-delivery-mediums EMAIL > /dev/null
echo "Invited $who as a $site editor. Cognito has emailed them a temporary password (check spam)."
echo "They sign in on the site: click 'Editors' at the bottom of the page."
