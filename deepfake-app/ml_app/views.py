from django.shortcuts import render, redirect
import torch
import torchvision
from torchvision import transforms, models
from torchvision.models import efficientnet_b0
from torch.utils.data import DataLoader
from torch.utils.data.dataset import Dataset
import os
import numpy as np
import cv2
import matplotlib.pyplot as plt
import matplotlib
matplotlib.use('Agg')  # Non-interactive backend for Django
import face_recognition
from torch.autograd import Variable
import time
import sys
from torch import nn
import json
import glob
import copy
from torchvision import models
import shutil
from PIL import Image as pImage
import time
from django.conf import settings
from .forms import VideoUploadForm

index_template_name = 'index.html'
predict_template_name = 'predict.html'

# ════════════════════════════════════════════════════════
# CONFIGURATION  — change these to modify behaviour
# ════════════════════════════════════════════════════════
im_size = 112           # 112 (fast) | 224 (better) | 299 (best, slow)
mean    = [0.485, 0.456, 0.406]
std     = [0.229, 0.224, 0.225]

# Reduce frames for faster testing
UNCERTAIN_THRESHOLD = 55

# Backbone — only change if you retrain the model
# 'resnext50' | 'efficientnet' | 'mobilenet' | 'resnet50'
BACKBONE = 'resnext50'

# Sequence model — only change if you retrain
# 'lstm' | 'transformer'
SEQUENCE_MODEL = 'lstm'

# Bidirectional LSTM — only change if you retrain
BIDIRECTIONAL_LSTM = False   # Must be False for existing pretrained weights

# ════════════════════════════════════════════════════════

sm = nn.Softmax(dim=1)
inv_normalize = transforms.Normalize(
    mean=-1 * np.divide(mean, std),
    std=np.divide([1, 1, 1], std)
)

train_transforms = transforms.Compose([
    transforms.ToPILImage(),
    transforms.Resize((im_size, im_size)),
    transforms.RandomHorizontalFlip(p=0.5),
    transforms.RandomRotation(degrees=10),
    transforms.ColorJitter(brightness=0.2, contrast=0.2),
    transforms.ToTensor(),
    transforms.Normalize(mean, std)
])

# ────────────────────────────────────────────────────────
# Attention Layer
# Weights each frame by its importance — focuses the model
# on the most suspicious moments in the video sequence.
# ────────────────────────────────────────────────────────
class AttentionLayer(nn.Module):
    def __init__(self, hidden_dim):
        super().__init__()
        self.attention = nn.Linear(hidden_dim, 1)

    def forward(self, lstm_output):
        scores  = self.attention(lstm_output)           # (batch, seq, 1)
        weights = torch.softmax(scores, dim=1)          # normalise across frames
        context = torch.sum(weights * lstm_output, dim=1)
        return context, weights.squeeze(-1)


# ────────────────────────────────────────────────────────
# Grad-CAM Implementation
# Research-grade explainability technique.
# Computes gradient of the class score w.r.t. the last
# convolutional feature map, producing a heatmap that
# highlights which spatial regions drove the prediction.
#
# Reference: Selvaraju et al., "Grad-CAM: Visual
# Explanations from Deep Networks via Gradient-based
# Localization", ICCV 2017.
# ────────────────────────────────────────────────────────
class GradCAM:
    """
    Hooks into the last conv layer of the CNN backbone,
    captures activations and gradients, and produces a
    normalised saliency map for each input frame.
    """

    def __init__(self, model):
        self.model       = model
        self.gradients   = None
        self.activations = None
        self._register_hooks()

    def _register_hooks(self):
        target_layer = list(self.model.model.children())[-1]

        def forward_hook(module, input, output):
            self.activations = output.detach()

        def backward_hook(module, grad_input, grad_output):
            self.gradients = grad_output[0].detach()

        target_layer.register_forward_hook(forward_hook)
        target_layer.register_full_backward_hook(backward_hook)

    def generate(self, img_tensor, class_idx=None):
        """
        img_tensor : (1, seq_len, C, H, W)
        Returns a list of (seq_len) numpy heatmaps, each (H, W) in [0,1].
        """
        self.model.zero_grad()
        img_tensor = img_tensor.to('cpu')

        fmap, logits = self.model(img_tensor)
        logits_soft  = sm(logits)

        if class_idx is None:
            class_idx = torch.argmax(logits_soft, dim=1).item()

        score = logits_soft[0, class_idx]
        self.model.zero_grad()
        score.backward(retain_graph=True)

        gradients   = self.gradients   # (N_frames, C, H, W)
        activations = self.activations # (N_frames, C, H, W)

        weights  = gradients.mean(dim=(2, 3), keepdim=True)  # (N, C, 1, 1)
        cam_raw  = (weights * activations).sum(dim=1)         # (N, h, w)
        cam_raw  = torch.relu(cam_raw)

        heatmaps = []
        for i in range(cam_raw.shape[0]):
            cam = cam_raw[i].cpu().numpy()
            cam = cv2.resize(cam, (im_size, im_size))
            if cam.max() > cam.min():
                cam = (cam - cam.min()) / (cam.max() - cam.min())
            else:
                cam = np.zeros_like(cam)
            heatmaps.append(cam)

        return heatmaps, class_idx


# ────────────────────────────────────────────────────────
# Helper: build CNN backbone
# ────────────────────────────────────────────────────────
def _build_backbone(name: str):
    if name == 'efficientnet':
        base = efficientnet_b0(weights=None)
        backbone = nn.Sequential(*list(base.children())[:-2])
        feat_dim = 1280
    elif name == 'mobilenet':
        base = models.mobilenet_v3_small(weights=None)
        backbone = nn.Sequential(*list(base.children())[:-2])
        feat_dim = 576
    elif name == 'resnet50':
        base = models.resnet50(weights=None)
        backbone = nn.Sequential(*list(base.children())[:-2])
        feat_dim = 2048
    else:
        base = models.resnext50_32x4d(weights=None)
        backbone = nn.Sequential(*list(base.children())[:-2])
        feat_dim = 2048
    return backbone, feat_dim


# ────────────────────────────────────────────────────────
# Main Model
# ────────────────────────────────────────────────────────
class Model(nn.Module):

    def __init__(
        self,
        num_classes,
        latent_dim     = 2048,
        lstm_layers    = 1,
        hidden_dim     = 2048,
        bidirectional  = BIDIRECTIONAL_LSTM,
        backbone       = BACKBONE,
        sequence_model = SEQUENCE_MODEL,
    ):
        super().__init__()

        self.backbone_name       = backbone
        self.sequence_model_name = sequence_model
        self.bidirectional       = bidirectional

        self.model, self.feature_dim = _build_backbone(backbone)
        self.avgpool = nn.AdaptiveAvgPool2d(1)

        if sequence_model == 'transformer':
            self.transformer = nn.TransformerEncoder(
                nn.TransformerEncoderLayer(
                    d_model=self.feature_dim,
                    nhead=8,
                    dim_feedforward=self.feature_dim,
                    dropout=0.1,
                    batch_first=True,
                ),
                num_layers=2,
            )
            linear_in = self.feature_dim
        else:
            self.lstm = nn.LSTM(
                self.feature_dim,
                hidden_dim,
                lstm_layers,
                batch_first=False,
                bidirectional=bidirectional,
                bias=False,
            )
            lstm_out_dim = hidden_dim * (2 if bidirectional else 1)
            if bidirectional:
                self.attention = AttentionLayer(lstm_out_dim)
            linear_in = lstm_out_dim

        self.relu    = nn.LeakyReLU()
        self.dp      = nn.Dropout(0.4)
        self.linear1 = nn.Linear(linear_in, num_classes)

    def forward(self, x):
        batch_size, seq_length, c, h, w = x.shape
        x    = x.view(batch_size * seq_length, c, h, w)
        fmap = self.model(x)
        x    = self.avgpool(fmap)
        x    = x.view(batch_size, seq_length, self.feature_dim)

        if self.sequence_model_name == 'transformer':
            x   = self.transformer(x)
            out = self.dp(self.linear1(x[:, -1, :]))
        else:
            x_lstm, _ = self.lstm(x, None)
            if self.bidirectional:
                attended, _ = self.attention(x_lstm)
                out = self.dp(self.linear1(attended))
            else:
                out = self.dp(self.linear1(x_lstm[:, -1, :]))

        return fmap, out


# ────────────────────────────────────────────────────────
# Dataset — evenly-spaced frame sampling
# ────────────────────────────────────────────────────────
class validation_dataset(Dataset):
    def __init__(self, video_names, sequence_length=60, transform=None):
        self.video_names = video_names
        self.transform   = transform
        self.count       = sequence_length

    def __len__(self):
        return len(self.video_names)

    def __getitem__(self, idx):
        video_path   = self.video_names[idx]
        all_frames   = list(self.frame_extract(video_path))
        total_frames = len(all_frames)

        if total_frames == 0:
            raise ValueError(f"Could not read any frames from {video_path}")

        indices = (
            np.linspace(0, total_frames - 1, self.count, dtype=int)
            if total_frames >= self.count
            else list(range(total_frames))
        )

        frames = []
        for i in indices:
            frame = all_frames[i]
            faces = face_recognition.face_locations(frame)
            try:
                top, right, bottom, left = faces[0]
                frame = frame[top:bottom, left:right, :]
            except Exception:
                pass
            frames.append(self.transform(frame))
            if len(frames) == self.count:
                break

        while len(frames) < self.count:
            frames.append(frames[-1])

        frames = torch.stack(frames)[:self.count]
        return frames.unsqueeze(0)

    def frame_extract(self, path):
        vidObj = cv2.VideoCapture(path)
        ok = 1
        while ok:
            ok, image = vidObj.read()
            if ok:
                yield image


# ────────────────────────────────────────────────────────
# Utility helpers
# ────────────────────────────────────────────────────────
def im_convert(tensor, video_file_name=""):
    image = tensor.to("cpu").clone().detach().squeeze()
    image = inv_normalize(image).numpy().transpose(1, 2, 0).clip(0, 1)
    return image


def predict(model, img, path='./', video_file_name=""):
    fmap, logits  = model(img.to('cpu'))
    logits        = sm(logits)
    _, prediction = torch.max(logits, 1)
    confidence    = logits[:, int(prediction.item())].item() * 100
    print('Confidence of prediction:', confidence)
    return [int(prediction.item()), confidence]


# ────────────────────────────────────────────────────────
# Grad-CAM visualisation (paper-quality output)
# ────────────────────────────────────────────────────────
def generate_gradcam_images(model, video_dataset_item, frames,
                             sequence_length, video_file_name_only,
                             faces_cropped_images):
    gradcam        = GradCAM(model)
    gradcam_names  = []

    try:
        img_tensor = video_dataset_item.clone()
        heatmaps, predicted_class = gradcam.generate(img_tensor)

        n_maps  = len(heatmaps)
        indices = np.linspace(0, n_maps - 1, min(5, n_maps), dtype=int)

        for idx in indices:
            cam       = heatmaps[idx]
            cam_color = cv2.applyColorMap(np.uint8(255 * cam), cv2.COLORMAP_JET)

            frame_idx   = min(idx + 1, len(frames) - 1)
            base_frame  = frames[frame_idx]
            base_rgb    = cv2.cvtColor(base_frame, cv2.COLOR_BGR2RGB)
            base_resized = cv2.resize(base_rgb, (im_size, im_size))
            base_bgr    = cv2.cvtColor(base_resized, cv2.COLOR_RGB2BGR)

            overlay  = cv2.addWeighted(base_bgr, 0.6, cam_color, 0.4, 0)
            out_name = f"{video_file_name_only}_gradcam_{idx}.png"
            out_path = os.path.join(
                settings.PROJECT_DIR, 'uploaded_images', out_name
            )
            cv2.imwrite(out_path, overlay)
            gradcam_names.append(out_name)

    except Exception as e:
        print(f"Grad-CAM generation failed: {e}")

    return gradcam_names


# ────────────────────────────────────────────────────────
# Frame-level confidence timeline
# Runs the model per-frame and charts fake probability
# over time — useful for temporal analysis in papers.
# ────────────────────────────────────────────────────────
def generate_confidence_timeline(model, video_dataset_item,
                                  sequence_length, video_file_name_only):
    chart_name   = None
    frame_scores = []

    try:
        img_tensor = video_dataset_item
        seq_len    = img_tensor.shape[1]
        fake_probs = []

        with torch.no_grad():
            for i in range(seq_len):
                single = img_tensor[:, i:i+1, :, :, :]
                padded = single.repeat(1, seq_len, 1, 1, 1)
                _, logits = model(padded.to('cpu'))
                probs     = sm(logits)
                fake_prob = probs[0, 0].item() * 100
                fake_probs.append(fake_prob)
                frame_scores.append((i + 1, round(fake_prob, 1)))

        # Draw chart
        fig, ax = plt.subplots(figsize=(10, 3))
        fig.patch.set_facecolor('#0d1117')
        ax.set_facecolor('#0d1117')

        x = list(range(1, len(fake_probs) + 1))
        ax.fill_between(x, fake_probs, alpha=0.3, color='#e63946')
        ax.plot(x, fake_probs, color='#e63946', linewidth=2)
        ax.axhline(y=50, color='#ffffff', linestyle='--',
                   linewidth=0.8, alpha=0.4, label='50% threshold')

        ax.set_xlabel('Frame Index', color='#aaaaaa', fontsize=10)
        ax.set_ylabel('Fake Probability (%)', color='#aaaaaa', fontsize=10)
        ax.set_title('Frame-level Fake Probability Timeline',
                     color='#ffffff', fontsize=12, pad=10)
        ax.tick_params(colors='#666666')
        ax.set_ylim(0, 100)
        for spine in ax.spines.values():
            spine.set_edgecolor('#333333')
        ax.legend(facecolor='#1a1a2e', labelcolor='#aaaaaa', fontsize=9)

        plt.tight_layout()
        chart_name = f"{video_file_name_only}_timeline.png"
        plt.savefig(
            os.path.join(settings.PROJECT_DIR, 'uploaded_images', chart_name),
            dpi=100, bbox_inches='tight', facecolor='#0d1117'
        )
        plt.close()

    except Exception as e:
        print(f"Timeline generation failed: {e}")

    return chart_name, frame_scores


# ────────────────────────────────────────────────────────
# Basic CAM heatmap (kept for comparison with Grad-CAM)
# ────────────────────────────────────────────────────────
def plot_heat_map(i, model, img, path='./', video_file_name=''):
    fmap, logits   = model(img.to('cpu'))
    weight_softmax = model.linear1.weight.detach().cpu().numpy()
    logits         = sm(logits)
    _, prediction  = torch.max(logits, 1)
    idx            = np.argmax(logits.detach().cpu().numpy())
    bz, nc, h, w   = fmap.shape
    out = np.dot(
        fmap[i].detach().cpu().numpy().reshape((nc, h * w)).T,
        weight_softmax[idx, :].T,
    )
    predict_map = out.reshape(h, w)
    predict_map = predict_map - np.min(predict_map)
    predict_img = predict_map / (np.max(predict_map) + 1e-8)
    predict_img = np.uint8(255 * predict_img)
    out         = cv2.resize(predict_img, (im_size, im_size))
    heatmap     = cv2.applyColorMap(out, cv2.COLORMAP_JET)
    base_img    = im_convert(img[:, -1, :, :, :], video_file_name)
    result      = heatmap * 0.5 + base_img * 0.8 * 255
    heatmap_name = f"{video_file_name}_heatmap_{i}.png"
    image_name   = os.path.join(
        settings.PROJECT_DIR, 'uploaded_images', heatmap_name
    )
    cv2.imwrite(image_name, result)
    return image_name


# ────────────────────────────────────────────────────────
# Ensemble prediction
# ────────────────────────────────────────────────────────
def ensemble_predict(models_list, img):
    all_confidences, all_predictions = [], []
    for mdl in models_list:
        pred, conf = predict(mdl, img)
        all_predictions.append(pred)
        all_confidences.append(conf)
    final_pred     = max(set(all_predictions), key=all_predictions.count)
    avg_confidence = sum(all_confidences) / len(all_confidences)
    return final_pred, avg_confidence


# ────────────────────────────────────────────────────────
# Model file selection
# ────────────────────────────────────────────────────────
def get_accurate_model(sequence_length):
    list_models = glob.glob(
        os.path.join(settings.PROJECT_DIR, "models", "*.pt")
    )
    model_names    = [os.path.basename(p) for p in list_models]
    sequence_model = [
        n for n in model_names
        if len(n.split("_")) > 3 and n.split("_")[3].isdigit()
        and int(n.split("_")[3]) == sequence_length
    ]

    if len(sequence_model) > 1:
        accuracy    = [n.split("_")[1] for n in sequence_model]
        final_model = sequence_model[accuracy.index(max(accuracy))]
    elif len(sequence_model) == 1:
        final_model = sequence_model[0]
    elif model_names:
        final_model = model_names[0]
    else:
        raise FileNotFoundError("No model files found in models/ directory")

    return final_model


ALLOWED_VIDEO_EXTENSIONS = {'mp4', 'gif', 'webm', 'avi', '3gp', 'wmv', 'flv', 'mkv'}


def allowed_video_file(filename):
    return filename.rsplit('.', 1)[1].lower() in ALLOWED_VIDEO_EXTENSIONS


# ════════════════════════════════════════════════════════
# Django Views
# ════════════════════════════════════════════════════════
def index(request):
    if request.method == 'GET':
        form = VideoUploadForm()
        for key in ('file_name', 'preprocessed_images', 'faces_cropped_images'):
            request.session.pop(key, None)
        return render(request, index_template_name, {"form": form})

    form = VideoUploadForm(request.POST, request.FILES)
    if not form.is_valid():
        return render(request, index_template_name, {"form": form})

    video_file      = form.cleaned_data['upload_video_file']
    video_file_ext  = video_file.name.split('.')[-1]
    sequence_length = form.cleaned_data['sequence_length']

    if video_file.content_type.split('/')[0] in settings.CONTENT_TYPES:
        if video_file.size > int(settings.MAX_UPLOAD_SIZE):
            form.add_error("upload_video_file", "Maximum file size 100 MB")
            return render(request, index_template_name, {"form": form})

    if sequence_length <= 0:
        form.add_error("sequence_length", "Sequence Length must be greater than 0")
        return render(request, index_template_name, {"form": form})

    if not allowed_video_file(video_file.name):
        form.add_error("upload_video_file", "Only video files are allowed")
        return render(request, index_template_name, {"form": form})

    saved_name = f"uploaded_file_{int(time.time())}.{video_file_ext}"
    with open(os.path.join(settings.PROJECT_DIR, 'uploaded_videos', saved_name), 'wb') as f:
        shutil.copyfileobj(video_file, f)

    request.session['file_name']       = os.path.join(
        settings.PROJECT_DIR, 'uploaded_videos', saved_name
    )
    request.session['sequence_length'] = sequence_length
    return redirect('ml_app:predict')


def predict_page(request):
    if request.method != "GET" or 'file_name' not in request.session:
        return redirect("ml_app:home")

    video_file      = request.session['file_name']
    sequence_length = request.session.get('sequence_length', 20)

    video_file_name      = os.path.basename(video_file)
    video_file_name_only = video_file_name.split('.')[0]

    video_dataset = validation_dataset(
        [video_file], sequence_length=sequence_length, transform=train_transforms
    )

    # Load model
    model      = Model(num_classes=2).cpu()
    model_name = get_accurate_model(sequence_length)
    model.load_state_dict(torch.load(os.path.join(settings.PROJECT_DIR, 'models', model_name), map_location='cpu'), strict=False)
    model.eval()
    start_time = time.time()

    # Read all frames
    cap, frames = cv2.VideoCapture(video_file), []
    while cap.isOpened():
        ret, frame = cap.read()
        if not ret:
            break
        frames.append(frame)
    cap.release()

    # Save preprocessed frames for display
    preprocessed_images = []
    for i in range(1, sequence_length + 1):
        if i >= len(frames):
            break
        img  = pImage.fromarray(cv2.cvtColor(frames[i], cv2.COLOR_BGR2RGB), 'RGB')
        name = f"{video_file_name_only}_preprocessed_{i}.png"
        img.save(os.path.join(settings.PROJECT_DIR, 'uploaded_images', name))
        preprocessed_images.append(name)

    # Face cropping
    faces_cropped_images, faces_found = [], 0
    padding = 40
    for i in range(1, sequence_length + 1):
        if i >= len(frames):
            break
        locs = face_recognition.face_locations(frames[i])
        if not locs:
            continue
        top, right, bottom, left = locs[0]
        crop = frames[i][max(0, top-padding):bottom+padding,
                          max(0, left-padding):right+padding]
        img  = pImage.fromarray(cv2.cvtColor(crop, cv2.COLOR_BGR2RGB), 'RGB')
        name = f"{video_file_name_only}_cropped_faces_{i}.png"
        img.save(os.path.join(settings.PROJECT_DIR, 'uploaded_images', name))
        faces_found += 1
        faces_cropped_images.append(name)

    if faces_found == 0:
        return render(request, predict_template_name, {"no_faces": True})

    try:
        video_item  = video_dataset[0]
        pred_result = predict(model, video_item, video_file_name_only)
        confidence  = round(pred_result[1], 1)

        if confidence < UNCERTAIN_THRESHOLD:
            output = "UNCERTAIN"
        elif pred_result[0] == 1:
            output = "REAL"
        else:
            output = "FAKE"

        # Grad-CAM (research-grade explainability)
        print("<=== | Running Grad-CAM | ===>")
        gradcam_images = generate_gradcam_images(
            model, video_item, frames,
            sequence_length, video_file_name_only,
            faces_cropped_images
        )
        print(f"Grad-CAM: {len(gradcam_images)} images generated")

        # Frame-level confidence timeline
        print("<=== | Generating Confidence Timeline | ===>")
        timeline_chart, frame_scores = generate_confidence_timeline(
            model, video_item, sequence_length, video_file_name_only
        )
        print("Timeline chart saved:", timeline_chart)

        # Basic CAM heatmaps (for comparison with Grad-CAM)
        heatmap_images = []
        for j in range(min(5, sequence_length)):
            try:
                hp = plot_heat_map(j, model, video_item, './', video_file_name_only)
                heatmap_images.append(os.path.basename(hp))
            except Exception as he:
                print(f"Heatmap {j} failed: {he}")

        processing_time = round(time.time() - start_time, 1)
        print(f"Total: {processing_time}s | Result: {output} | Confidence: {confidence}%")

        return render(request, predict_template_name, {
            'preprocessed_images': preprocessed_images,
            'heatmap_images':       heatmap_images,
            'gradcam_images':       gradcam_images,
            'timeline_chart':       timeline_chart,
            'frame_scores':         frame_scores,
            'faces_cropped_images': faces_cropped_images,
            'original_video':       video_file_name,
            'models_location':      os.path.join(settings.PROJECT_DIR, 'models'),
            'output':               output,
            'confidence':           confidence,
            'processing_time':      processing_time,
            'sequence_length':      sequence_length,
            'backbone':             BACKBONE,
            'sequence_model':       SEQUENCE_MODEL,
        })

    except Exception as e:
        print("Error during prediction:", str(e))
        import traceback; traceback.print_exc()
        return render(request, 'cuda_full.html')


def about(request):
    return render(request, 'about.html')

def handler404(request, exception):
    return render(request, '404.html', status=404)

def cuda_full(request):
    return render(request, 'cuda_full.html')

