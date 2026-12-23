"""Apply all Cloud Shell test fixes to the AI supply chain codelab markdown.
Safe to run more than once. Usage: python3 fix_codelab.py ai-supply-chain-gke-codelab.md
"""
import re, sys, pathlib

p = pathlib.Path(sys.argv[1])
s = p.read_text()

ENV_BLOCK = '''Write all lab variables to a file, so any new Cloud Shell tab (or a reconnected session) can reload them with one command:

```bash
cat > ~/aisc-env.sh <<'EOF'
export PROJECT_ID=$(gcloud config get-value project 2>/dev/null)
export PROJECT_NUMBER=$(gcloud projects describe $PROJECT_ID --format='value(projectNumber)')
export REGION=us-central1
export ZONE=us-central1-a
export CLUSTER_NAME=ai-supply-chain-demo
export REPO=ai-models
export IMAGE=$REGION-docker.pkg.dev/$PROJECT_ID/$REPO/opt-125m-vllm
export SIGNER=$(gcloud config get-value account 2>/dev/null)
export KEYRING=binauthz-keys
export KEY=ai-model-attestor-key
export NOTE_ID=ai-model-attestor-note
export ATTESTOR_ID=ai-model-attestor
export BINAUTHZ_SA=service-$PROJECT_NUMBER@gcp-sa-binaryauthorization.iam.gserviceaccount.com
[ -f ~/aisc-digests.sh ] && source ~/aisc-digests.sh
[ -f ~/aisc-venv/bin/activate ] && source ~/aisc-venv/bin/activate
true
EOF

source ~/aisc-env.sh
echo "Project: $PROJECT_ID | Signer: $SIGNER"

gcloud config set compute/region $REGION
gcloud config set compute/zone $ZONE
```

<aside class="negative">
Cloud Shell variables do not carry over between tabs or after a disconnect. Every later step starts with <code>source ~/aisc-env.sh</code>. If a command fails with an empty project or image name, run it again.
</aside>'''

LOAD = '''Load your lab variables (required in every new Cloud Shell tab):

```bash
source ~/aisc-env.sh
```

'''

# 1. Replace the original export block in "Set up your environment"
if "~/aisc-env.sh <<'EOF'" not in s:
    s, n = re.subn(
        r"Open \*\*Cloud Shell\*\* from the Google Cloud console and set your variables\.\n\n```bash\nexport PROJECT_ID=.*?\n```",
        "Open **Cloud Shell** from the Google Cloud console.\n\n" + ENV_BLOCK.replace("\\", "\\\\"),
        s, count=1, flags=re.S)
    assert n == 1, "Could not find the environment export block"

# 2. Second-tab instruction in the cluster step
s = s.replace("Re-run the `export` block from the previous step in the new tab.",
              "Run `source ~/aisc-env.sh` in the new tab.")

# 3. Load variables at the top of every later step
steps = ["Create the GKE cluster", "Sign the model with Sigstore",
         "Build the inference image behind a verification gate",
         "Create the attestor and attest the verified image", "Install k8s-aibom",
         "Enforce Binary Authorization", "Deploy and test admission",
         "Generate the runtime AI-BOM", "Clean up"]
for title in steps:
    m = re.search(r"## " + re.escape(title) + r"\nDuration: [0-9:]+\n\n", s)
    assert m, "Step not found: " + title
    if not s[m.end():].startswith("Load your lab variables"):
        s = s[:m.end()] + LOAD + s[m.end():]

# 4. Tool install: pinned version plus undeclared dependencies
s = re.sub(r"pip install --upgrade pip[^\n]*model-signing[^\n]*",
           'pip install --upgrade pip "model-signing==1.1.1" certifi pyopenssl huggingface_hub', s)

# 5. Download only the files vLLM needs (the hf CLI takes one value per flag)
s = s.replace("Download the model. Skip the TensorFlow and Flax weights; vLLM only needs the PyTorch files.",
              "Download only the files vLLM needs: config, tokenizer and PyTorch weights.")
s = s.replace('  --exclude "*.h5" "*.msgpack"',
              '  --include "*.json" \\\n  --include "*.txt" \\\n  --include "pytorch_model.bin"')

# 6. Out-of-band sign-in for Cloud Shell
s = re.sub(r"model_signing sign \./model --signature \./opt-125m\.sig(?! --oauth_force_oob)",
           "model_signing sign ./model --signature ./opt-125m.sig --oauth_force_oob", s)

# 7. Flag spelling in model-signing 1.1.1
s = s.replace("--identity-provider", "--identity_provider")

# 8. Accurate note about the pinned version, plus same-account warning
NOTE = ('<aside class="positive">\nThe lab pins <code>model-signing</code> 1.1.1. That release imports '
        '<code>certifi</code> and <code>pyopenssl</code> without declaring them, so they are installed '
        'explicitly. Its flags use underscores (<code>--identity_provider</code>, <code>--oauth_force_oob</code>).\n</aside>')
i = s.find("If your installed version rejects")
if i != -1:
    a0 = s.rfind('<aside class="positive">', 0, i)
    a1 = s.find("</aside>", i) + len("</aside>")
    s = s[:a0] + NOTE + s[a1:]
WARN = ('<aside class="negative">\nSign in on the Sigstore page with the <b>same Google account</b> that '
        '<code>$SIGNER</code> prints. If they differ, verification fails with '
        '<code>Certificate\'s SANs do not match</code>.\n</aside>\n\n')
anchor = "Verify the signature against the identity you expect:"
if "Certificate's SANs do not match" not in s and anchor in s:
    s = s.replace(anchor, WARN + anchor, 1)

# 9. Persist image digests so later tabs still have them
DIG = 'echo "good: $GOOD_DIGEST"\necho "bad:  $BAD_DIGEST"'
if DIG in s and "aisc-digests.sh" not in s.split(DIG)[1][:200]:
    s = s.replace(DIG, DIG + '\n\ncat > ~/aisc-digests.sh <<EOF\nexport GOOD_DIGEST=$GOOD_DIGEST\nexport BAD_DIGEST=$BAD_DIGEST\nEOF', 1)

# 10. Clean up the helper files too
s = re.sub(r"rm -rf ~/aisc ~/aisc-venv$", "rm -rf ~/aisc ~/aisc-venv ~/aisc-env.sh ~/aisc-digests.sh", s, flags=re.M)


# 11. Enable Cloud Build with the other APIs
if "cloudbuild.googleapis.com" not in s:
    s = s.replace("  containeranalysis.googleapis.com\n```",
                  "  containeranalysis.googleapis.com \\\n  cloudbuild.googleapis.com\n```", 1)

# 12. Rewrite step 5 to build with Cloud Build (Cloud Shell pushes to Artifact Registry can be blocked)
STEP5_BODY = """Binary Authorization checks **container images**, not model files. To make it enforce model integrity, you bake the verified model into the image and only attest images that passed the signature check.

<aside class="negative">
<b>Key design point:</b> if a workload downloads weights at startup (from Hugging Face, Cloud Storage or anywhere else), Binary Authorization cannot see them. In production, either bake weights into the image as shown here, or verify them inside the cluster with a tool such as the Sigstore Model Validation Operator.
</aside>

You build the image with **Cloud Build**, which runs on Google's infrastructure and pushes straight to Artifact Registry. This avoids Cloud Shell disk limits and networks that block pushes from Cloud Shell.

Allow the Cloud Build service account to push images and write logs:

```bash
cd ~/aisc
CB_SA=$(gcloud builds get-default-service-account \\
  --format='value(serviceAccountEmail)' | sed 's|.*/||')
gcloud projects add-iam-policy-binding $PROJECT_ID \\
  --member="serviceAccount:$CB_SA" --role=roles/artifactregistry.writer \\
  --condition=None --quiet > /dev/null
gcloud projects add-iam-policy-binding $PROJECT_ID \\
  --member="serviceAccount:$CB_SA" --role=roles/logging.logWriter \\
  --condition=None --quiet > /dev/null
echo "Cloud Build service account: $CB_SA"
```

Create the Dockerfile:

```bash
cat > Dockerfile <<'EOF'
ARG VLLM_CPU_IMAGE=public.ecr.aws/q9t5s3a7/vllm-cpu-release-repo:latest
FROM ${VLLM_CPU_IMAGE}

ARG MODEL_DIR=model
COPY ${MODEL_DIR}/ /models/opt-125m/
COPY opt-125m.sig /models/opt-125m.sig

# Never fetch weights from the network at runtime.
ENV HF_HUB_OFFLINE=1 \\
    TRANSFORMERS_OFFLINE=1 \\
    VLLM_CPU_KVCACHE_SPACE=1
EOF
```

<aside class="positive">
For a production pipeline, pin <code>VLLM_CPU_IMAGE</code> to a specific version tag or digest instead of <code>latest</code>.
</aside>

Create the Cloud Build config. It takes the model folder and the image tag as inputs:

```bash
cat > cloudbuild.yaml <<'EOF'
steps:
- name: gcr.io/cloud-builders/docker
  args: ['build', '--build-arg', 'MODEL_DIR=${_MODEL_DIR}', '-t', '${_IMAGE}:${_TAG}', '.']
images: ['${_IMAGE}:${_TAG}']
EOF
```

Write the gate script. It submits a build only if the model signature verifies:

```bash
cat > gate-and-build.sh <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
MODEL_DIR="$1"
TAG="$2"

echo ">> Verifying model signature for ${MODEL_DIR}"
model_signing verify "./${MODEL_DIR}" \\
  --signature ./opt-125m.sig \\
  --identity "${SIGNER}" \\
  --identity_provider https://accounts.google.com

echo ">> Signature OK. Building ${IMAGE}:${TAG} with Cloud Build"
gcloud builds submit --config cloudbuild.yaml \\
  --substitutions=_MODEL_DIR="${MODEL_DIR}",_IMAGE="${IMAGE}",_TAG="${TAG}" .
EOF
chmod +x gate-and-build.sh
```

Run it for the genuine model. The first build pulls the vLLM CPU base image, so it takes about 5 to 10 minutes:

```bash
./gate-and-build.sh model v1
```

Look for `Verification succeeded` followed by `STATUS: SUCCESS`.

Run it for the tampered model. The gate stops it before any build starts:

```bash
./gate-and-build.sh model-tampered v1-tampered || echo "Gate blocked the tampered model"
```

Now simulate an attacker or a careless engineer who skips the gate and pushes the tampered image directly:

```bash
gcloud builds submit --config cloudbuild.yaml \\
  --substitutions=_MODEL_DIR=model-tampered,_IMAGE=$IMAGE,_TAG=v1-tampered .
```

Record both digests and save them to a file, so later steps and new tabs can use them. Binary Authorization works on digests, not tags:

```bash
export GOOD_DIGEST=$(gcloud artifacts docker images describe $IMAGE:v1 \\
  --format='value(image_summary.digest)')
export BAD_DIGEST=$(gcloud artifacts docker images describe $IMAGE:v1-tampered \\
  --format='value(image_summary.digest)')
echo "good: $GOOD_DIGEST"
echo "bad:  $BAD_DIGEST"

cat > ~/aisc-digests.sh <<EOF
export GOOD_DIGEST=$GOOD_DIGEST
export BAD_DIGEST=$BAD_DIGEST
EOF
```

The two digests must be different. The tampered image is now in your registry, just as it could be in a real incident. The next steps make sure it can never run.

"""
m = re.search(r"(## Build the inference image behind a verification gate\nDuration: [0-9:]+\n\n"
              r"Load your lab variables.*?source ~/aisc-env.sh\n```\n\n)(.*?)(?=## Create the attestor)", s, re.S)
assert m, "Step 5 not found"
if "gcloud builds submit --config cloudbuild.yaml" not in m.group(2):
    s = s[:m.start(2)] + STEP5_BODY + s[m.end(2):]

# 13. Clarify the attestation list output in step 6
s = s.replace("Confirm it exists:\n\n```bash\ngcloud container binauthz attestations list \\\n  --attestor=$ATTESTOR_ID --attestor-project=$PROJECT_ID\n```",
              "Confirm it exists. You should see exactly one entry, whose `resourceUri` ends with your good digest:\n\n```bash\ngcloud container binauthz attestations list \\\n  --attestor=$ATTESTOR_ID --attestor-project=$PROJECT_ID\n```")
s = s.replace("Create a Cloud KMS signing key for the attestor:",
              "Create a Cloud KMS signing key for the attestor. These commands print nothing when they succeed:")

# 14. Diagram and Docker auth no longer needed with Cloud Build
s = s.replace("docker build (model baked in) ──► Artifact Registry", "Cloud Build (model baked in) ──► Artifact Registry")
s = s.replace("Create the Artifact Registry repository and let Docker push to it:", "Create the Artifact Registry repository:")
s = s.replace("\n\ngcloud auth configure-docker $REGION-docker.pkg.dev --quiet\n```", "\n```")

p.write_text(s)
print("Patched", p)
for k in ["--exclude", "--identity-provider", "If your installed version rejects"]:
    print(f"  old pattern {k!r} remaining: {s.count(k)}")
print("  steps loading variables:", s.count("source ~/aisc-env.sh\n```"))
print("  step 5 uses Cloud Build:", "gcloud builds submit --config cloudbuild.yaml" in s)
print("  docker push remaining:", s.count("docker push"))
