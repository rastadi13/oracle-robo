"""
Robo do GitHub: a cada rodada faz UMA tentativa de criar a VM Always Free
(VM.Standard.A1.Flex, 1 OCPU / 6 GB, Ubuntu 24.04, 50 GB) na Oracle Cloud (Sao Paulo).
- Se ja existir uma maquina "homeassistant" (criada aqui ou pelo robo do laptop), nao cria outra.
- Quando der certo: abre uma Issue "MAQUINA ORACLE CRIADA" e desliga este agendamento.
A chave da Oracle fica nos Secrets do repositorio (nunca no codigo).
"""
import os
import sys
import json
import urllib.request

import re

import oci


def esconder(texto):
    """Repositorio publico: nunca mostrar OCIDs nos logs/Issues."""
    return re.sub(r"ocid1\.[A-Za-z0-9._-]+", "ocid1...(escondido)", str(texto))

NOME = "homeassistant"
SHAPE = "VM.Standard.A1.Flex"
# Rodadas alternam: impar = maquina grande (4/24), par = pequena (1/6).
# Execucao manual pode escolher OCPUS/MEMORIA_GB.
if os.environ.get("OCPUS"):
    OCPUS = int(os.environ["OCPUS"]); MEMORIA_GB = int(os.environ.get("MEMORIA_GB", "6"))
elif int(os.environ.get("GITHUB_RUN_NUMBER", "1")) % 2 == 1:
    OCPUS, MEMORIA_GB = 4, 24
else:
    OCPUS, MEMORIA_GB = 1, 6
DISCO_GB = 50
REGIAO = "sa-saopaulo-1"
# Chave SSH publica (a privada fica so no laptop do Diego: %USERPROFILE%\oracle-robo\ssh-key)
CHAVE_SSH = ("ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAILpyON2K/XPoZj54PbBK/9ZD7X9qQ/j2cGgTkrJSDmSA "
             "homeassistant")


def github(metodo, caminho, dados=None):
    url = f"https://api.github.com/repos/{os.environ['GITHUB_REPOSITORY']}{caminho}"
    req = urllib.request.Request(url, method=metodo, data=json.dumps(dados).encode() if dados else None,
                                 headers={"Authorization": f"Bearer {os.environ['GITHUB_TOKEN']}",
                                          "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(req) as r:
        return r.status


def avisar_e_desligar(texto):
    open("PARAR", "w").write("1")
    texto = esconder(texto)
    print(texto)
    try:
        github("POST", "/issues", {"title": "MAQUINA ORACLE CRIADA", "body": texto})
    except Exception as e:
        print("Nao consegui abrir a Issue:", e)
    try:
        for wf in ("robo.yml", "continuo.yml"):
            try:
                github("PUT", f"/actions/workflows/{wf}/disable")
            except Exception:
                pass
        print("Agendamento desligado.")
    except Exception as e:
        print("Nao consegui desligar o agendamento:", e)


def main():
    faltando = [n for n in ("OCI_USER", "OCI_TENANCY", "OCI_FINGERPRINT", "OCI_KEY")
                if not os.environ.get(n, "").strip()]
    if faltando:
        print("Faltam estes Segredos no GitHub (Settings > Secrets and variables > Actions):",
              ", ".join(faltando))
        sys.exit(1)
    def achar(nome, padrao):
        bruto = os.environ[nome]
        m = re.search(padrao, bruto)
        if not m:
            print(f"Segredo {nome} parece errado (tamanho {len(bruto)}, linhas {bruto.count(chr(10)) + 1}).")
            return bruto.strip()
        return m.group(0)

    config = {
        "user": achar("OCI_USER", r"ocid1\.user\.[A-Za-z0-9._-]+"),
        "tenancy": achar("OCI_TENANCY", r"ocid1\.tenancy\.[A-Za-z0-9._-]+"),
        "fingerprint": achar("OCI_FINGERPRINT", r"([0-9a-fA-F]{2}:){15}[0-9a-fA-F]{2}"),
        "key_content": os.environ["OCI_KEY"],
        "region": REGIAO,
    }
    oci.config.validate_config(config)
    comp = config["tenancy"]
    compute = oci.core.ComputeClient(config)
    net = oci.core.VirtualNetworkClient(config)
    ident = oci.identity.IdentityClient(config)

    for i in compute.list_instances(comp).data:
        if i.shape == SHAPE and i.lifecycle_state not in ("TERMINATED", "TERMINATING"):
            avisar_e_desligar(f"Ja existe uma maquina A1 ({i.lifecycle_state}). Veja no painel da Oracle.")
            return

    ad = ident.list_availability_domains(comp).data[0].name
    subnet = next(s for s in net.list_subnets(comp).data
                  if s.lifecycle_state == "AVAILABLE" and not s.prohibit_public_ip_on_vnic)
    imgs = compute.list_images(comp, operating_system="Canonical Ubuntu", operating_system_version="24.04",
                               shape=SHAPE, sort_by="TIMECREATED", sort_order="DESC").data
    img = next(i for i in imgs if "Minimal" not in i.display_name)

    detalhes = oci.core.models.LaunchInstanceDetails(
        compartment_id=comp, availability_domain=ad, display_name=NOME, shape=SHAPE,
        shape_config=oci.core.models.LaunchInstanceShapeConfigDetails(ocpus=OCPUS, memory_in_gbs=MEMORIA_GB),
        source_details=oci.core.models.InstanceSourceViaImageDetails(image_id=img.id,
                                                                     boot_volume_size_in_gbs=DISCO_GB),
        create_vnic_details=oci.core.models.CreateVnicDetails(subnet_id=subnet.id, assign_public_ip=True),
        metadata={"ssh_authorized_keys": CHAVE_SSH})
    import time
    for tentativa in (1, 2, 3):
        try:
            inst = compute.launch_instance(detalhes).data
            break
        except oci.exceptions.ServiceError as e:
            if e.status == 429 and tentativa < 3:
                print("Oracle pediu para esperar (o robo do laptop tambem esta pedindo). Espero 60 s...")
                time.sleep(60)
                continue
            erro = e
            inst = None
            break
    if inst is None:
        e = erro
        if e.status == 500 or "capacity" in str(e.message).lower():
            print(f"Sem capacidade ({OCPUS} OCPU / {MEMORIA_GB} GB). Tento de novo na proxima rodada.")
            return
        if e.status == 429:
            print("Oracle pediu para esperar (muitas tentativas). Tento na proxima rodada.")
            return
        print(esconder(f"ERRO {e.status} {e.code}: {e.message}"))
        sys.exit(1)
    avisar_e_desligar(f"SUCESSO! Maquina criada ({OCPUS} OCPU / {MEMORIA_GB} GB). Veja no painel da Oracle.\n"
                      "A chave SSH e a do laptop (oracle-robo\\ssh-key).")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print(esconder(f"Falha: {type(e).__name__}: {e}"))
        sys.exit(1)
