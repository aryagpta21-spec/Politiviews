#!/bin/bash
# Manage PolitiViews admins: people who see the #admin page (visitors, AI spending, position groups). Admins can
# also use the editor tools. Run in AWS CloudShell from the repository folder:
#   infra/add-admin.sh production you@example.com            make someone an admin (invites them if they're new)
#   infra/add-admin.sh production you@example.com --remove   take admin away (they stay an editor)
#   infra/add-admin.sh production --list                     list the admins
# Use "staging" for the staging site, which has its own accounts. The change applies the next time the person signs
# in (or within an hour).
set -euo pipefail
site="${1:-}"; who="${2:-}"; what="${3:-add}"
case "$site" in staging|production) ;; *) sed -n '2,9p' "$0"; exit 1 ;; esac
[ -n "$who" ] || { sed -n '2,9p' "$0"; exit 1; }
export AWS_REGION="${AWS_REGION:-us-east-1}"
stack="PolitiViews-${site^}"
pool=$(aws cloudformation describe-stacks --stack-name "$stack" \
         --query "Stacks[0].Outputs[?OutputKey=='EditorsUserPoolId'].OutputValue" --output text)
[ -n "$pool" ] && [ "$pool" != None ] || { echo "No sign-in for $site yet. Deploy the infrastructure first."; exit 1; }

if [ "$who" = "--list" ]; then
  # shellcheck disable=SC2016  # backticks are JMESPath literals, not shell
  aws cognito-idp list-users-in-group --user-pool-id "$pool" --group-name admins \
    --query 'Users[].[Attributes[?Name==`email`]|[0].Value, UserStatus, Enabled]' --output table
  exit 0
fi
case "$who" in *@*.*) ;; *) echo "That doesn't look like an email address: $who"; exit 1 ;; esac

if [ "$what" = "--remove" ]; then
  aws cognito-idp admin-remove-user-from-group --user-pool-id "$pool" --username "$who" --group-name admins
  aws cognito-idp admin-user-global-sign-out --user-pool-id "$pool" --username "$who" || true
  echo "$who is no longer a $site admin (still an editor). Their open session ends within an hour."
  exit 0
fi

if ! aws cognito-idp admin-get-user --user-pool-id "$pool" --username "$who" > /dev/null 2>&1; then
  aws cognito-idp admin-create-user --user-pool-id "$pool" --username "$who" \
    --user-attributes Name=email,Value="$who" Name=email_verified,Value=true \
    --desired-delivery-mediums EMAIL > /dev/null
  echo "Invited $who (Cognito has emailed them a temporary password; check spam)."
fi
aws cognito-idp admin-add-user-to-group --user-pool-id "$pool" --username "$who" --group-name admins
echo "$who is now a $site admin. They see 'Admin' in the menu after signing in (sign out and in again if already signed in)."
