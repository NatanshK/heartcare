# model_definition.py
import torch
import torch.nn as nn


class ResBlock(nn.Module):
    def __init__(self, in_channels, out_channels, stride=1, kernel_size=15):
        super().__init__()
        padding = (kernel_size - 1) // 2
        self.main = nn.Sequential(
            nn.Conv1d(in_channels, out_channels, kernel_size, stride, padding),
            nn.BatchNorm1d(out_channels),
            nn.ReLU(),
            nn.Conv1d(out_channels, out_channels, kernel_size, 1, padding),
            nn.BatchNorm1d(out_channels)
        )
        self.shortcut = (nn.Sequential(
            nn.Conv1d(in_channels, out_channels, 1, stride),
            nn.BatchNorm1d(out_channels)
        ) if (stride != 1 or in_channels != out_channels) else nn.Identity())
        self.relu = nn.ReLU()

    def forward(self, x):
        return self.relu(self.main(x) + self.shortcut(x))

class DSULayer(nn.Module):
    def __init__(self, p):
        super().__init__()
        self.p = p

    def forward(self, x):
        if not self.training or torch.rand(1).item() > self.p or x.size(0) < 2:
            return x
        mean = x.mean(dim=[0,2], keepdim=True)
        std  = x.std(dim=[0,2], keepdim=True)
        perm = x[torch.randperm(x.size(0))]
        p_mean = perm.mean(dim=[0,2], keepdim=True)
        p_std  = perm.std(dim=[0,2], keepdim=True)
        return (x - mean) / (std + 1e-6) * p_std + p_mean

class ECGNet12(nn.Module):
    def __init__(self,
                 in_channels: int = 12,
                 base_filters: int = 128,
                 kernel_size: int = 31,
                 dsu_p: float = 0.33236098984624246,
                 drop1: float = 0.1887247862219859,
                 drop2: float = 0.21212521534875425):
        super().__init__()
        self.encoder = nn.Sequential(
            nn.Conv1d(in_channels, base_filters, kernel_size, stride=2, padding=(kernel_size-1)//2),
            nn.BatchNorm1d(base_filters),
            nn.ReLU(),
            ResBlock(base_filters, base_filters, kernel_size=kernel_size),
            ResBlock(base_filters, base_filters, kernel_size=kernel_size),
            nn.MaxPool1d(2),
            ResBlock(base_filters, base_filters*2, stride=2, kernel_size=kernel_size),
            ResBlock(base_filters*2, base_filters*2, kernel_size=kernel_size),
            ResBlock(base_filters*2, base_filters*4, stride=2, kernel_size=kernel_size),
            ResBlock(base_filters*4, base_filters*4, kernel_size=kernel_size),
            DSULayer(p=dsu_p)
        )
        self.gru = nn.GRU(base_filters*4, base_filters*2, batch_first=True, bidirectional=True)
        self.classifier = nn.Sequential(
            nn.Dropout(drop1),
            nn.Linear(base_filters*4, base_filters*2),
            nn.ReLU(),
            nn.Dropout(drop2),
            nn.Linear(base_filters*2, 1)
        )

    def forward(self, x):
        x = self.encoder(x)
        x = x.permute(0, 2, 1)
        _, h = self.gru(x)
        h = torch.cat((h[-2], h[-1]), dim=1)
        return self.classifier(h).squeeze(1)