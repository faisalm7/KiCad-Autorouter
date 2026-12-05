# Private entry in the native conversation

**Ask AI** is optional. **Send** first prepares a local review of the provider, project facts and maximum charge for this request. **Send one request** in the review authorizes that transfer. Applying a change on the drawing is a separate editor action.

In the revised dialog, you can read the disclosure with the API key field empty. Entering the first character starts a 90-second timer. Typing or clearing the field does not extend it. Cancel or expiry returns the draft to the pane. Choose **Send** there to prepare a fresh review against the current design.

**Keep in memory for one follow-up** is off by default. If selected, Copperpath can reuse that key in the same editor, for the same profile, for up to five minutes. Each follow-up still shows its own data and spending limit. A retained key's original expiry also applies while the follow-up review is open. Changing the model, turning off **Ask AI**, cancelling the private review or closing the editor clears the retained key. The conversation transcript and engineering receipts keep their own lifetimes.

The completed editor pilot incurred one empty-dialog timeout before either hosted request. From each ready review to its send job, 379.5 s and 296.2 s elapsed, including test coordination and waiting for the operator. The provider took 3.24 s and 2.71 s to respond. Those intervals do not reveal whether the operator chose memory retention or how many times they typed a key. [Installed journey](../evidence/native-haiku-editor-delivery-001.json)

## Saving a credential across launches

The current choice is session memory. A future **Save on this Mac** option would need a separate owner decision covering implementation and testing of persistent storage. Each user would opt in for a named provider account and have a **Forget saved key** control. Per-request sharing, spending and design approval would remain explicit.

On macOS, the proposed implementation would store one generic password per provider endpoint and account in the app's private Data Protection Keychain, with synchronization disabled and access limited to an unlocked device. Lookup, replacement and removal would target only the chosen account's item. This policy would require re-entry on another Mac. [Apple’s password item guidance](https://developer.apple.com/documentation/security/adding-a-password-to-the-keychain) · [Data Protection Keychain](https://developer.apple.com/documentation/security/ksecusedataprotectionkeychain) · [Device-only unlocked access](https://developer.apple.com/documentation/security/ksecattraccessiblewhenunlockedthisdeviceonly)

Copperpath’s prepared Mac installation uses ad hoc signing. Before offering persistent storage, verify access for the particular signed process, test upgrade and removal with a synthetic item, and handle refusal or an unavailable keychain by offering private entry. Apple ties private access groups to a code-signed application identity. Giving both editor processes access would require an explicit decision about their identities and access group. The storage investigation used documentation only. [Installation and signing](native-editor-installation.md) · [Apple’s access-group rules](https://developer.apple.com/documentation/security/sharing-access-to-keychain-items-among-a-collection-of-apps)
