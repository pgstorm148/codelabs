summary: Sign model weights with Sigstore, gate them into a container image, enforce admission with Binary Authorization, and inventory what is actually running on GKE with k8s-aibom.
id: ai-supply-chain-gke-aibom-binauthz
categories: cloud, security, kubernetes, ai
tags: gke, binary-authorization, sigstore, aibom, vllm
environments: Web
status: Published
feedback link: https://github.com/pgstorm148/codelabs/issues
authors: Prakhar Gandhi
duration: 85

# Securing the AI Supply Chain on GKE: Signed Models, Admission Control and a Runtime AI-BOM

## Overview
Duration: 4:00

Your application container is signed. Your base image is scanned. But can you prove that the **model weights** served in production are the exact ones your team approved, and not a swapped or tampered artifact?

A signed container that downloads its model at startup proves nothing about the model. This codelab closes that gap with three layers:

1. **Integrity**: sign the model directory with Sigstore (`model-signing`, OpenSSF Model Signing format) and verify it in a CI-style gate.
2. **Enforcement**: bake the verified model into an inference image, attest that image with a Cloud KMS key, and let **Binary Authorization** block any image that did not pass the gate.
3. **Inventory**: run **k8s-aibom** to produce a CycloneDX 1.6 ML-BOM of what AI is actually running in the cluster.

### What you'll build

```
model files ──► model_signing sign ──► model_signing verify (gate)
                                              │ pass
                                              ▼
                         Cloud Build (model baked in) ──► Artifact Registry
                                              │
                                              ▼
                      Binary Authorization attestation (Cloud KMS key)
                                              │
                                              ▼
               GKE admission: attested digest ✅   tampered image ❌
                                              │
                                              ▼
                         k8s-aibom ──► CycloneDX 1.6 ML-BOM
```

### What you'll learn

* How to sign and verify a model with Sigstore keyless signing.
* How to turn a model signature check into an image attestation.
* How to enforce `REQUIRE_ATTESTATION` with Binary Authorization on GKE.
* How to install k8s-aibom and export a runtime ML-BOM.

### What you'll need

* A Google Cloud project with billing enabled and the Owner role (or equivalent).
* A Google account you can sign in with in a browser (for Sigstore keyless signing).
* Basic familiarity with `gcloud`, `kubectl` and Docker.

<aside class="negative">
<b>Cost:</b> this lab creates a 2-node <code>n2-standard-4</code> GKE cluster, an Artifact Registry repository and a Cloud KMS key. Run the cleanup step when you finish. New users may be eligible for the Google Cloud free trial.
</aside>

## Set up your environment
Duration: 5:00

Open **Cloud Shell** from the Google Cloud console.

Write all lab variables to a file, so any new Cloud Shell tab (or a reconnected session) can reload them with one command:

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
</aside>

Enable the APIs this lab uses:

```bash
gcloud services enable \
  container.googleapis.com \
  artifactregistry.googleapis.com \
  cloudkms.googleapis.com \
  binaryauthorization.googleapis.com \
  containeranalysis.googleapis.com \
  cloudbuild.googleapis.com
```

<aside class="positive">
Sigstore keyless signing uses the public-good Sigstore service (Fulcio and Rekor). There is no Google Cloud API to enable for it.
</aside>

Create the Artifact Registry repository:

```bash
gcloud artifacts repositories create $REPO \
  --repository-format=docker \
  --location=$REGION \
  --description="Signed AI model inference images"
```

## Create the GKE cluster
Duration: 8:00

Load your lab variables (required in every new Cloud Shell tab):

```bash
source ~/aisc-env.sh
```

Create a Standard cluster with Binary Authorization enforcement turned on. The project's default policy allows everything, so nothing is blocked until you change the policy later.

```bash
gcloud container clusters create $CLUSTER_NAME \
  --zone=$ZONE \
  --num-nodes=2 \
  --machine-type=n2-standard-4 \
  --workload-pool=$PROJECT_ID.svc.id.goog \
  --binauthz-evaluation-mode=PROJECT_SINGLETON_POLICY_ENFORCE
```

<aside class="positive">
<b>Why n2 and not e2?</b> The vLLM CPU image is built for AVX-512. E2 machines can land on CPUs without it and crash with <code>Illegal instruction</code>. N2 uses Intel Cascade Lake or Ice Lake, which support AVX-512.
</aside>

Cluster creation takes about 5 minutes. Continue to the next step in a **second Cloud Shell tab** (click **+**) while it runs. Run `source ~/aisc-env.sh` in the new tab.

When it finishes, connect:

```bash
gcloud container clusters get-credentials $CLUSTER_NAME --zone=$ZONE
kubectl get nodes
```

## Sign the model with Sigstore
Duration: 10:00

Load your lab variables (required in every new Cloud Shell tab):

```bash
source ~/aisc-env.sh
```

You will sign a small open model, `facebook/opt-125m`, so the lab runs on CPUs.

Create a Python virtual environment and install the tools:

```bash
python3 -m venv ~/aisc-venv
source ~/aisc-venv/bin/activate
pip install --upgrade pip "model-signing==1.1.1" certifi pyopenssl huggingface_hub
```

Download only the files vLLM needs: config, tokenizer and PyTorch weights

```bash
mkdir -p ~/aisc && cd ~/aisc
hf download facebook/opt-125m \
  --local-dir ./model \
  --include "*.json" \
  --include "*.txt" \
  --include "pytorch_model.bin"
rm -rf ./model/.cache
ls -lh ./model
```

<aside class="negative">
Remove <code>model/.cache</code> before signing. The signature covers every file in the directory, and the Hugging Face download cache is not part of the model.
</aside>

Sign the directory. Keep the signature **outside** the model directory:

```bash
model_signing sign ./model --signature ./opt-125m.sig --oauth_force_oob
```

Cloud Shell has no local browser, so the CLI prints a sign-in URL. Open it, sign in with the Google account in `$SIGNER`, and paste the verification code back into Cloud Shell. Sigstore issues a short-lived certificate for that identity and records the signature in the Rekor transparency log.

<aside class="negative">
Sign in on the Sigstore page with the <b>same Google account</b> that <code>$SIGNER</code> prints. If they differ, verification fails with <code>Certificate's SANs do not match</code>.
</aside>

Verify the signature against the identity you expect:

```bash
model_signing verify ./model \
  --signature ./opt-125m.sig \
  --identity "$SIGNER" \
  --identity_provider https://accounts.google.com
```

<aside class="positive">
The lab pins <code>model-signing</code> 1.1.1. That release imports <code>certifi</code> and <code>pyopenssl</code> without declaring them, so they are installed explicitly. Its flags use underscores (<code>--identity_provider</code>, <code>--oauth_force_oob</code>).
</aside>

### Prove that tampering is detected

Copy the model and flip one byte in the weights:

```bash
cp -r ./model ./model-tampered
printf '\x01' | dd of=./model-tampered/pytorch_model.bin bs=1 seek=4096 conv=notrunc

model_signing verify ./model-tampered \
  --signature ./opt-125m.sig \
  --identity "$SIGNER" \
  --identity_provider https://accounts.google.com
```

Verification fails because the file hash no longer matches the signed manifest. You will use this tampered copy again later.

## Build the inference image behind a verification gate
Duration: 10:00

Load your lab variables (required in every new Cloud Shell tab):

```bash
source ~/aisc-env.sh
```

Binary Authorization checks **container images**, not model files. To make it enforce model integrity, you bake the verified model into the image and only attest images that passed the signature check.

<aside class="negative">
<b>Key design point:</b> if a workload downloads weights at startup (from Hugging Face, Cloud Storage or anywhere else), Binary Authorization cannot see them. In production, either bake weights into the image as shown here, or verify them inside the cluster with a tool such as the Sigstore Model Validation Operator.
</aside>

You build the image with **Cloud Build**, which runs on Google's infrastructure and pushes straight to Artifact Registry. This avoids Cloud Shell disk limits and networks that block pushes from Cloud Shell.

Allow the Cloud Build service account to push images and write logs:

```bash
cd ~/aisc
CB_SA=$(gcloud builds get-default-service-account \
  --format='value(serviceAccountEmail)' | sed 's|.*/||')
gcloud projects add-iam-policy-binding $PROJECT_ID \
  --member="serviceAccount:$CB_SA" --role=roles/artifactregistry.writer \
  --condition=None --quiet > /dev/null
gcloud projects add-iam-policy-binding $PROJECT_ID \
  --member="serviceAccount:$CB_SA" --role=roles/logging.logWriter \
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
ENV HF_HUB_OFFLINE=1 \
    TRANSFORMERS_OFFLINE=1 \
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
model_signing verify "./${MODEL_DIR}" \
  --signature ./opt-125m.sig \
  --identity "${SIGNER}" \
  --identity_provider https://accounts.google.com

echo ">> Signature OK. Building ${IMAGE}:${TAG} with Cloud Build"
gcloud builds submit --config cloudbuild.yaml \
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
gcloud builds submit --config cloudbuild.yaml \
  --substitutions=_MODEL_DIR=model-tampered,_IMAGE=$IMAGE,_TAG=v1-tampered .
```

Record both digests and save them to a file, so later steps and new tabs can use them. Binary Authorization works on digests, not tags:

```bash
export GOOD_DIGEST=$(gcloud artifacts docker images describe $IMAGE:v1 \
  --format='value(image_summary.digest)')
export BAD_DIGEST=$(gcloud artifacts docker images describe $IMAGE:v1-tampered \
  --format='value(image_summary.digest)')
echo "good: $GOOD_DIGEST"
echo "bad:  $BAD_DIGEST"

cat > ~/aisc-digests.sh <<EOF
export GOOD_DIGEST=$GOOD_DIGEST
export BAD_DIGEST=$BAD_DIGEST
EOF
```

The two digests must be different. The tampered image is now in your registry, just as it could be in a real incident. The next steps make sure it can never run.

## Create the attestor and attest the verified image
Duration: 10:00

Load your lab variables (required in every new Cloud Shell tab):

```bash
source ~/aisc-env.sh
```

Create a Cloud KMS signing key for the attestor. These commands print nothing when they succeed:

```bash
export KEYRING=binauthz-keys
export KEY=ai-model-attestor-key

gcloud kms keyrings create $KEYRING --location=global

gcloud kms keys create $KEY \
  --keyring=$KEYRING \
  --location=global \
  --purpose=asymmetric-signing \
  --default-algorithm=ec-sign-p256-sha256
```

Create the Container Analysis note that will hold attestations:

```bash
export NOTE_ID=ai-model-attestor-note

curl -sS -X POST \
  "https://containeranalysis.googleapis.com/v1/projects/$PROJECT_ID/notes/?noteId=$NOTE_ID" \
  -H "Authorization: Bearer $(gcloud auth print-access-token)" \
  -H "Content-Type: application/json" \
  -d '{"attestation": {"hint": {"human_readable_name": "AI model signature gate"}}}'
```

Allow the Binary Authorization service agent to read attestations on the note:

```bash
export BINAUTHZ_SA=service-$PROJECT_NUMBER@gcp-sa-binaryauthorization.iam.gserviceaccount.com

curl -sS -X POST \
  "https://containeranalysis.googleapis.com/v1/projects/$PROJECT_ID/notes/$NOTE_ID:setIamPolicy" \
  -H "Authorization: Bearer $(gcloud auth print-access-token)" \
  -H "Content-Type: application/json" \
  -d "{\"resource\": \"projects/$PROJECT_ID/notes/$NOTE_ID\",
       \"policy\": {\"bindings\": [{
         \"role\": \"roles/containeranalysis.notes.occurrences.viewer\",
         \"members\": [\"serviceAccount:$BINAUTHZ_SA\"]}]}}"
```

Create the attestor and attach the KMS public key:

```bash
export ATTESTOR_ID=ai-model-attestor

gcloud container binauthz attestors create $ATTESTOR_ID \
  --attestation-authority-note=$NOTE_ID \
  --attestation-authority-note-project=$PROJECT_ID

gcloud beta container binauthz attestors public-keys add \
  --attestor=$ATTESTOR_ID \
  --keyversion-project=$PROJECT_ID \
  --keyversion-location=global \
  --keyversion-keyring=$KEYRING \
  --keyversion-key=$KEY \
  --keyversion=1
```

Attest **only** the image that passed the gate:

```bash
gcloud beta container binauthz attestations sign-and-create \
  --artifact-url="$IMAGE@$GOOD_DIGEST" \
  --attestor=$ATTESTOR_ID \
  --attestor-project=$PROJECT_ID \
  --keyversion-project=$PROJECT_ID \
  --keyversion-location=global \
  --keyversion-keyring=$KEYRING \
  --keyversion-key=$KEY \
  --keyversion=1
```

Confirm it exists. You should see exactly one entry, whose `resourceUri` ends with your good digest:

```bash
gcloud container binauthz attestations list \
  --attestor=$ATTESTOR_ID --attestor-project=$PROJECT_ID
```

<aside class="positive">
In a real pipeline, the gate script and <code>sign-and-create</code> run in the same CI job (for example Cloud Build), under a service account that is the only identity allowed to use the KMS key. Engineers can push images, but they cannot mint attestations.
</aside>

## Install k8s-aibom
Duration: 6:00

Load your lab variables (required in every new Cloud Shell tab):

```bash
source ~/aisc-env.sh
```

Install k8s-aibom **before** you lock down admission so you can see its image in the cluster. The CRDs chart is installed first so later Helm upgrades work cleanly.

```bash
helm install k8s-aibom-crds oci://ghcr.io/googlecloudplatform/charts/k8s-aibom-crds \
  --version 1.6.2 --namespace k8s-aibom-system --create-namespace

helm install k8s-aibom oci://ghcr.io/googlecloudplatform/charts/k8s-aibom \
  --version 1.6.2 --namespace k8s-aibom-system

kubectl get pods -n k8s-aibom-system
```

Check which image the controller runs. You will allowlist its registry path in the policy:

```bash
kubectl get deploy -n k8s-aibom-system \
  -o jsonpath='{.items[*].spec.template.spec.containers[*].image}{"\n"}'
```

Build the `kubectl aibom` plugin from source, at the same version as the controller. Go is preinstalled in Cloud Shell:

```bash
mkdir -p ~/bin
git clone --depth 1 --branch v1.6.2 \
  https://github.com/GoogleCloudPlatform/k8s-aibom.git ~/k8s-aibom
(cd ~/k8s-aibom && go build -o ~/bin/kubectl-aibom ./cmd/kubectl-aibom)
export PATH=$HOME/bin:$PATH
grep -q 'HOME/bin' ~/aisc-env.sh || echo 'export PATH=$HOME/bin:$PATH' >> ~/aisc-env.sh
kubectl aibom --help | head -5
```

<aside class="positive">
<code>go install ...@latest</code> does not work for this plugin, because the module's <code>go.mod</code> uses <code>replace</code> directives. Building from a clone avoids that. The plugin is optional: every step below also shows the plain <code>kubectl</code> command.
</aside>

Create a namespace for the workload and opt it in. k8s-aibom only inspects namespaces carrying this label:

```bash
kubectl create namespace inference --dry-run=client -o yaml | kubectl apply -f -
kubectl label namespace inference aibom.k8saibom.dev/enabled=true --overwrite
kubectl get namespace inference --show-labels
```

## Enforce Binary Authorization
Duration: 5:00

Load your lab variables (required in every new Cloud Shell tab):

```bash
source ~/aisc-env.sh
```

Write a policy that requires your attestor for every image, except Google-maintained GKE system images (`globalPolicyEvaluationMode: ENABLE`) and the k8s-aibom controller:

```bash
cat > binauthz-policy.yaml <<EOF
globalPolicyEvaluationMode: ENABLE
admissionWhitelistPatterns:
- namePattern: ghcr.io/googlecloudplatform/**
defaultAdmissionRule:
  evaluationMode: REQUIRE_ATTESTATION
  enforcementMode: ENFORCED_BLOCK_AND_AUDIT_LOG
  requireAttestationsBy:
  - projects/$PROJECT_ID/attestors/$ATTESTOR_ID
EOF

gcloud container binauthz policy import binauthz-policy.yaml
```

<aside class="negative">
If the controller image you printed in the previous step is not under <code>ghcr.io/googlecloudplatform/</code>, change <code>namePattern</code> to match it. Otherwise the controller cannot restart once enforcement is on.
</aside>

Wait about 30 seconds for the policy to propagate.

## Deploy and test admission
Duration: 10:00

Load your lab variables (required in every new Cloud Shell tab):

```bash
source ~/aisc-env.sh
```

### The tampered image is denied

```bash
kubectl run tampered-test -n inference --image="$IMAGE@$BAD_DIGEST"
```

Expected: `Error from server (VIOLATES_POLICY)` ending with:

```
denied by attestor projects/PROJECT_ID/attestors/ai-model-attestor:
No attestations found that were valid and signed by a key trusted by the attestor
```

### A tag is denied too

```bash
kubectl run tag-test -n inference --image="$IMAGE:v1"
```

Expected: `Expected digest with sha256 scheme, but got tag or malformed digest`. Attestations are bound to digests. A mutable tag cannot be verified, so it is rejected even though it points at the good image.

### The attested image is admitted

```bash
cat > inference-deployment.yaml <<EOF
apiVersion: apps/v1
kind: Deployment
metadata:
  name: secure-inference
  namespace: inference
  labels:
    app: secure-inference
spec:
  replicas: 1
  selector:
    matchLabels:
      app: secure-inference
  template:
    metadata:
      labels:
        app: secure-inference
    spec:
      containers:
      - name: vllm-server
        image: $IMAGE@$GOOD_DIGEST
        args:
        - "--model"
        - "/models/opt-125m"
        - "--served-model-name"
        - "opt-125m"
        - "--dtype"
        - "float32"
        ports:
        - containerPort: 8000
        resources:
          requests:
            cpu: "3"
            memory: 8Gi
          limits:
            memory: 10Gi
        readinessProbe:
          httpGet:
            path: /health
            port: 8000
          initialDelaySeconds: 60
          periodSeconds: 10
        volumeMounts:
        - name: dshm
          mountPath: /dev/shm
      volumes:
      - name: dshm
        emptyDir:
          medium: Memory
          sizeLimit: 2Gi
EOF

kubectl apply -f inference-deployment.yaml
kubectl rollout status deploy/secure-inference -n inference --timeout=10m
```

The first start pulls a large image and loads vLLM, so allow 3 to 6 minutes. If the pod stays `Pending` with `Insufficient cpu`, lower the CPU request from `3` to `2` in the YAML and apply it again.

Send a request to confirm the signed model is serving:

```bash
kubectl port-forward -n inference deploy/secure-inference 8000:8000 >/dev/null 2>&1 &
sleep 5
curl -s localhost:8000/v1/completions \
  -H "Content-Type: application/json" \
  -d '{"model": "opt-125m", "prompt": "Supply chain security means", "max_tokens": 20}' | jq
kill %1
```

Optional: check the denials in Cloud Logging with this query:

```
resource.type="k8s_cluster"
protoPayload.response.reason="VIOLATES_POLICY"
```

## Generate the runtime AI-BOM
Duration: 7:00

Load your lab variables (required in every new Cloud Shell tab):

```bash
source ~/aisc-env.sh
```

k8s-aibom has been watching the `inference` namespace. List what it found:

```bash
kubectl aibom summary -n inference
kubectl get aibom -n inference
```

Find where your image is running, by image name or by digest:

```bash
kubectl aibom find --image opt-125m-vllm -A
kubectl aibom find --digest $GOOD_DIGEST -A
```

If the AIBOM list is empty, wait 30 seconds and try again. The controller needs a moment to process a new workload.

View the decoded ML-BOM for the deployment. AIBOM resources are named `<group>-<kind>-<name>`:

```bash
kubectl aibom view apps-deployment-secure-inference -n inference
```

Export the CycloneDX 1.6 document as evidence:

```bash
kubectl get aibom apps-deployment-secure-inference -n inference \
  -o jsonpath='{.status.bomDocument.inline.data}' | base64 --decode > ai-bom.json

jq '.specVersion, (.components[] | {type, name, version})' ai-bom.json
```

Check that the BOM is intact:

```bash
kubectl aibom verify apps-deployment-secure-inference -n inference
```

### Read the summary like an auditor

Your summary looks like this:

```
NAME                              CATEGORY   RUNTIME  MODELS            CONFIDENCE  SIGNED    READY
apps-deployment-secure-inference  inference  -        /models/opt-125m  declared    unsigned  True
```

Each column tells you something:

* **CATEGORY `inference`**: k8s-aibom recognized this as an AI inference workload, even though nobody registered it.
* **MODELS `/models/opt-125m`, CONFIDENCE `declared`**: the model identity comes from the workload's own `--model` argument. It is what the workload *claims*, recorded with the evidence it was read from.
* **RUNTIME `-`**: the runtime was not attributed, because the image is your own (`opt-125m-vllm` in Artifact Registry), not a stock `vllm/vllm-openai` image on the detection allowlist. Custom images are common in production. That is why the image **digest**, which the BOM records, matters more than the name.
* **SIGNED `unsigned`**: k8s-aibom has not been given trust roots, so it does not know about your Sigstore signature. The model *was* verified, by your gate and by Binary Authorization. The inventory and the enforcement are separate controls, and an auditor should see both.

<aside class="positive">
To make k8s-aibom mark models as <i>verified</i> itself, configure trust roots and signer-identity constraints in <code>AIBOMControllerConfig</code> under <code>spec.verification</code>. See the k8s-aibom README. Until then, a valid signature without an identity constraint is recorded as <code>signature-valid-unconstrained</code> and never upgrades confidence on its own.
</aside>

## What this proves, and what it doesn't
Duration: 3:00

| Question an auditor asks | Evidence from this lab |
|---|---|
| Who approved these weights? | Sigstore certificate identity plus a Rekor transparency-log entry |
| Were they modified after approval? | `model_signing verify` hash check, enforced as a CI gate |
| Can an unapproved model reach production? | Binary Authorization `REQUIRE_ATTESTATION` on the image digest |
| What AI is actually running right now? | k8s-aibom CycloneDX 1.6 ML-BOM |

Known limits:

* Binary Authorization protects **images**. Weights pulled at runtime bypass it; bake them in or verify them in-cluster.
* The attestation is only as trustworthy as the pipeline that mints it. Restrict who can use the KMS key.
* The allowlist pattern exempts the k8s-aibom registry path. Keep allowlists as narrow as possible.
* Regulatory frameworks (for example the EU AI Act record-keeping duties or the NIST AI RMF) need more than this lab. These artifacts are supporting evidence, not compliance on their own.

## Clean up
Duration: 3:00

Load your lab variables (required in every new Cloud Shell tab):

```bash
source ~/aisc-env.sh
```

The simplest option is to delete the project. Otherwise, remove each resource:

```bash
gcloud container clusters delete $CLUSTER_NAME --zone=$ZONE --quiet
gcloud artifacts repositories delete $REPO --location=$REGION --quiet

gcloud container binauthz attestors delete $ATTESTOR_ID --quiet
curl -sS -X DELETE \
  "https://containeranalysis.googleapis.com/v1/projects/$PROJECT_ID/notes/$NOTE_ID" \
  -H "Authorization: Bearer $(gcloud auth print-access-token)"

cat > default-policy.yaml <<EOF
globalPolicyEvaluationMode: ENABLE
defaultAdmissionRule:
  evaluationMode: ALWAYS_ALLOW
  enforcementMode: ENFORCED_BLOCK_AND_AUDIT_LOG
EOF
gcloud container binauthz policy import default-policy.yaml

gcloud kms keys versions destroy 1 \
  --key=$KEY --keyring=$KEYRING --location=global --quiet

rm -rf ~/aisc ~/aisc-venv ~/aisc-env.sh ~/aisc-digests.sh
```

<aside class="positive">
Cloud KMS key rings and keys cannot be deleted. Destroying the key version stops billing for it.
</aside>

## Congratulations
Duration: 1:00

You built an AI supply chain control loop on Google Cloud:

* **Signed** model weights with Sigstore and caught a one-byte tamper.
* **Gated** image builds on that signature and attested only verified images.
* **Enforced** attestation at admission so tampered or tag-referenced images never run.
* **Inventoried** the running AI workload as a CycloneDX 1.6 ML-BOM.

### Learn more

* [k8s-aibom on GitHub](https://github.com/GoogleCloudPlatform/k8s-aibom)
* [Sigstore model-transparency (model-signing)](https://github.com/sigstore/model-transparency)
* [Binary Authorization documentation](https://cloud.google.com/binary-authorization/docs)
* [vLLM CPU installation](https://docs.vllm.ai/en/stable/getting_started/installation/cpu/)
