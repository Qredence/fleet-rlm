# Release 0.20.0: Users Bring Their Own Model and Daytona Keys

*   **Status:** Accepted
*   **Date:** 2026-12-29

## The problem

[Neon Auth](neon-auth-multi-user.md) separates people's projects, but every account would still spend the server's keys. Anyone who can sign up could run up the operator's model, Daytona, TypeSafe and Tavily bills.

## Decisions

| Question | Decision |
| --- | --- |
| Who brings keys | Every Neon Auth user except the administrators in `FLEET_ADMIN_USER_IDS`. `local` and `bearer` modes don't change. |
| Models | A user's own provider keys. The sub-model follows the primary model unless they choose another. |
| Sandboxes | Run in the user's own Daytona account, from an image built there. |
| TypeSafe and Tavily | The user's own key, or the feature is off. Without TypeSafe, Skills are picked by hand and memory isn't updated. |

## Never fall back to the server's keys

`accounts.py` decides whose keys a request uses. `Account.owner` is a user ID, or empty for the server's keys.

* Every function in `http/models.py` that opens a model **requires** an account, so the type checker reports a caller that forgets it.
* `Account.scope` removes the server's model, gateway and Tavily keys from the settings a user's work receives.
* That isn't enough alone, because DSPy also reads keys and addresses from the environment, such as `TYPESAFE_API_KEY` and `OPENAI_BASE_URL`. A user account therefore accepts only `provider/<id>/<model>` choices from its own providers. Each is opened with an explicit key and the provider's official address.
* A missing model or unreadable key refuses the turn with `409` before a run exists.
* A thread can still name a server model, or another user's provider, after a project transfer or a change of admin status. That choice is ignored and the user's primary model answers.

## Storage

Migration `0034_user_accounts` adds:

* `user_accounts`: one row per user, with model choices, encrypted Tavily and Daytona keys, and the state of the Daytona image.
* `llm_providers.owner_user_id`: empty means the server's. Names are unique per owner. A constraint keeps users' providers to an explicit key and an official address.
* `sessions.sandbox_user_id`: whose Daytona account holds the thread's sandbox. Empty means the server's.

Keys are encrypted with `FLEET_CREDENTIALS_ENCRYPTION_KEY`, as provider keys already were. The API returns only a hint, such as `sk-...9a4f`. A user's keys are also removed from activity, transcripts and traces.

There is no downgrade. Restore a backup branch instead.

## Official addresses only

Users can add OpenAI, Anthropic, Gemini, OpenRouter, xAI, Groq, DeepSeek and TypeSafe. Custom addresses, Ollama, vLLM and Neon AI Gateway stay with administrators. Otherwise any signed-in user could point the server at a host of their choice, and changing that host's DNS after the address check would reach the server's private network.

## Locks

* Choosing a model or deleting a provider locks the provider, then the account.
* Starting a turn locks the project, the thread, then the account.
* Changing a Daytona key locks the user's threads that hold sandboxes, then the account.

## Not included

Custom model addresses for users, sharing one user's keys with a team, spending caps per user, and storage per user. Files still use the server's bucket.
