# MCHOSE V9 Pro — Firmware sem prompt de microfone

Ferramentas e firmwares para remover os avisos de voz (*"Microphone on"* / *"Microphone off"*) do headset **MCHOSE V9 Pro** (dongle `291d:385d`, firmware `1.0.1.5`) sem cortar o áudio ao mutar/desmutar o microfone.

## Estrutura da pasta

```text
.
├── README.md
├── flash_v9pro.py                                  # Utilitário Linux (hidraw) para verificar versão e gravar firmware via dongle
├── patch_silent_mic.py                             # Script para remover apenas os prompts de microfone
├── patch_jm1_eq.py                                 # Script para aplicar EQ JM-1 (tilt) no perfil Música + mic silencioso
├── firmware-original/
│   ├── v9pro_headset_1015.bin                      # Firmware oficial 1.0.1.5 do headset (backup para restaurar)
│   ├── v9pro_dongle_0012.bin                       # Firmware oficial 0.0.1.2 do dongle (backup para restaurar)
│   └── perfis_eq_originais.json                    # Backup legível dos 3 perfis EQ de fábrica (Música, Game, Custom)
└── firmware-modificado/
    ├── v9pro_headset_1015_no_mic_cut.bin           # Firmware 1.0.1.5 sem prompt de mic e sem corte de áudio
    └── v9pro_headset_1015_jm1_tilt_no_mic_cut.bin  # Firmware 1.0.1.5 com EQ JM-1 (-1 dB/oct tilt) no perfil Música + mic silencioso
```

## O que foi alterado nos firmwares modificados

- **`v9pro_headset_1015_no_mic_cut.bin`**: apenas a partição de áudios (`tone.bin` / `fw0_sdfs`) foi modificada, renomeando `V_MICOFF.act` → `X_MICOFF.act` e `V_MICON.act` → `X_MICON.act` com todos os checksums (`sum32` e `CRC32`) recalculados.
- **`v9pro_headset_1015_jm1_tilt_no_mic_cut.bin`**: além do patch de microfone acima, substitui o perfil **Música** (`alcfg.bin` item `0x60` dentro do SDFS do `app.bin`) por um PEQ de 13 bandas (`preamp -3,4 dB`) calibrado para **Δ JM-1 DF (Tilt -1 dB/oct)** com base na média 50/50 das duas medições IEC 711 (`@boizoff` e `MCHOSE V9 PRO [1].txt`, descontando o EQ de fábrica do perfil `0x60`). Os perfis **Game** (`0xf0`) e **Custom** (`0xf1`), o bootloader (`mbrec.bin`) e os parâmetros (`param.bin`) permanecem 100% originais.

## Como usar (Linux)

Com o headset **ligado** e conectado no **dongle 2.4 GHz**:

### 1. Verificar comunicação e versões atuais (somente leitura)
```bash
sudo python3 flash_v9pro.py --check
```

### 2. Gravar o firmware com EQ JM-1 (perfil Música) + mic silencioso
```bash
sudo python3 flash_v9pro.py --flash firmware-modificado/v9pro_headset_1015_jm1_tilt_no_mic_cut.bin
```

### 3. Gravar apenas o firmware sem prompt de mic (EQ original de fábrica)
```bash
sudo python3 flash_v9pro.py --flash firmware-modificado/v9pro_headset_1015_no_mic_cut.bin
```

### 4. Restaurar o firmware original de fábrica
```bash
sudo python3 flash_v9pro.py --flash firmware-original/v9pro_headset_1015.bin
```

> Após o flash concluir (`SUCCESS!`), aguarde cerca de 30 segundos e ligue o headset manualmente. Não desconecte o dongle nem desligue o fone durante a transferência.

### Regerar os firmwares modificados (opcional)
```bash
python3 patch_silent_mic.py
python3 patch_jm1_eq.py
```

## Notas técnicas: Dongle (`0012` → `0013`) e PS5

- **Versões verificadas no hardware:** headset `1015` (`1.0.1.5`) e dongle `0012` (`0.0.1.2_2507081808`, backup salvo em `firmware-original/v9pro_dongle_0012.bin`).
- **Diferenças binárias da atualização do dongle `0012` → `0013` (`0.0.1.3_2606151128`):**
  - `tone.bin`, `mbrec.bin` e todos os 261 bytes dos descritores USB/UAC/HID são 100% idênticos (apenas `bcdDevice` mudou de `0x0012` para `0x0013`).
  - `param.bin` e `usrcfg.bin` mudaram apenas o identificador de versão/checksum.
  - `app.bin` descomprimido encolheu 144 bytes e removeu a string `update eq` próxima às rotinas de OTA remoto. O protocolo HID OTA (`0xAA` / `0x55` / `0x41`) continua compatível com `flash_v9pro.py`.
- **Comportamento de volume e pendência para teste no PS5:**
  - A rodinha do V9 Pro controla apenas o ganho interno do headset (volume independente do sistema operacional no Linux, Android e PS5).
  - No PS5, testar com o volume do console em 100% + rodinha do fone no máximo (após atualizar o dongle para `0013` e gravar o firmware JM-1).
  - Se o volume no PS5 continuar baixo, os pontos já mapeados para ajuste futuro no firmware do headset são: tabela de volume DAC/PA (`defcfg.bin` / `usrcfg.bin`) e preamp/limiter do DSP (`alcfg.bin` `0x60`, atualmente com `-3,4 dB` de preamp no perfil JM-1).
