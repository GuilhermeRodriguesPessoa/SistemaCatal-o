import sys
import os
sys.path.append(os.path.join(os.path.dirname(os.path.abspath(__file__)), 'libs'))

from http.server import SimpleHTTPRequestHandler, HTTPServer, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, urlparse
from html import escape
from datetime import datetime, timedelta
from http.cookies import SimpleCookie
import hashlib
import hmac
import json
import secrets
import threading
import time
from functools import lru_cache
from io import BytesIO
from armazenamento import Armazenamento
import traceback
import unicodedata
import uuid
from plano_corte import conteudo_plano_corte, ICONE_PLANO, gerar_pdf_plano
import firebase_admin
from firebase_admin import credentials, firestore
import base64

# --- CONEXÃO COM O FIREBASE (VIA SECRET FILE DO RENDER) ---
db = None
try:
    caminho_chave = '/etc/secrets/firebase-key.json'
    if os.path.exists(caminho_chave):
        cred = credentials.Certificate(caminho_chave)
        firebase_admin.initialize_app(cred)
        db = firestore.client()
        print("✅ SUCESSO: Conectado ao Firebase via Secret File!", flush=True)
    else:
        print("❌ ERRO: Arquivo firebase-key.json NÃO ENCONTRADO em /etc/secrets/", flush=True)
except Exception as e:
    print(f"❌ ERRO AO CONECTAR NO FIREBASE: {e}", flush=True)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_FILE = os.path.join(BASE_DIR, "dados_marmoraria.json")
PDF_DIR = os.path.join(BASE_DIR, "PDF_Orcamentos")
LOGO_FILE = os.path.join(BASE_DIR, "logo.png")
os.makedirs(PDF_DIR, exist_ok=True)

# --- ESTRUTURA PADRÃO CASO NÃO EXISTA NADA ---
ESTRUTURA_PADRAO = {
    "clientes": [], "materiais": [], "orcamentos": [],
    "formas_pagamento": [], "recebimentos": [], "usuarios": [], "auditoria": []
}

# --- FUNÇÕES DE LEITURA E ESCRITA ---
def carregar_dados_locais():
    print("📂 Lendo arquivo local dados_marmoraria.json como base inicial...", flush=True)
    try:
        with open(DATA_FILE, 'r', encoding='utf-8') as arquivo:
            return json.load(arquivo)
    except Exception as e:
        print(f"❌ Erro ao ler arquivo local: {e}", flush=True)
        return {k: [] for k in ESTRUTURA_PADRAO}

def carregar_dados():
    # Com Firebase configurado, um erro de leitura interrompe a inicialização:
    # assim dados locais antigos nunca são gravados por cima da nuvem.
    if armazenamento:
        return armazenamento.carregar(carregar_dados_locais, list(ESTRUTURA_PADRAO))
    return carregar_dados_locais()

def salvar_dados():
    global FALHA_GRAVACAO
    try:
        if not armazenamento:
            raise RuntimeError('Sem conexão com o Firebase')
        armazenamento.salvar(dados_geral)
        FALHA_GRAVACAO = None
        return True
    except Exception as e:
        FALHA_GRAVACAO = datetime.now()
        print(f"❌ Erro ao salvar no Firebase: {e}", flush=True)
        return False

def aviso_gravacao():
    if not FALHA_GRAVACAO:
        return ''
    return ("<div role='alert' style='background:#b00020;color:#fff;padding:14px 16px;border-radius:8px;margin-bottom:16px'>"
            "<b>Atenção: há alterações que ainda não foram gravadas na nuvem.</b><br>"
            "O sistema tenta gravar de novo a cada minuto. Se o aviso continuar, avise o responsável: "
            "se o servidor reiniciar antes, essas alterações serão perdidas.</div>")

def backup_diario():
    hoje = datetime.now().strftime('%Y-%m-%d')
    if armazenamento and not armazenamento.existe_backup(hoje):
        armazenamento.backup(dados_geral, hoje)
        armazenamento.limpar_backups_antigos()
        print(f"💾 Backup diário {hoje} criado.", flush=True)

def manutencao():
    """Regrava o que falhou (a cada minuto) e garante o backup do dia."""
    while True:
        try:
            if FALHA_GRAVACAO and armazenamento:
                salvar_dados()
            backup_diario()
        except Exception as e:
            print(f"❌ Erro na manutenção automática: {e}", flush=True)
        time.sleep(60)

# --- INICIALIZAÇÃO DOS DADOS ---
FALHA_GRAVACAO = None
armazenamento = Armazenamento(db) if db else None
dados_geral = carregar_dados()
banco_clientes = dados_geral["clientes"]
banco_materiais = dados_geral["materiais"]
banco_orcamentos = dados_geral["orcamentos"]
banco_formas_pagamento = dados_geral["formas_pagamento"]
banco_recebimentos = dados_geral["recebimentos"]
banco_usuarios = dados_geral["usuarios"]
banco_auditoria = dados_geral["auditoria"]
if not isinstance(dados_geral.get("rascunhos_orcamento"), dict):
    dados_geral["rascunhos_orcamento"] = {}
banco_rascunhos_orcamento = dados_geral["rascunhos_orcamento"]

MAX_RASCUNHOS_POR_VENDEDOR = 10
MAX_ITENS_RASCUNHO = 150

def _limpar_texto_rascunho(valor, limite=300):
    return str(valor or '').strip()[:limite]

def listar_rascunhos_vendedor(usuario):
    if not usuario:
        return []
    uid = str(usuario.get('id', ''))
    lista = banco_rascunhos_orcamento.get(uid)
    if not isinstance(lista, list):
        return []
    return sorted(
        [r for r in lista if isinstance(r, dict) and r.get('id')],
        key=lambda r: str(r.get('atualizado_em', '')),
        reverse=True,
    )

def obter_rascunho_vendedor(usuario, rascunho_id):
    if not usuario or not rascunho_id:
        return None
    return next((r for r in listar_rascunhos_vendedor(usuario) if r.get('id') == rascunho_id), None)

def salvar_rascunho_vendedor(usuario, rascunho_id, payload):
    if not usuario or not rascunho_id or not isinstance(payload, dict):
        return None
    uid = str(usuario.get('id', ''))
    rid = _limpar_texto_rascunho(rascunho_id, 64)
    if not rid:
        return None
    itens_brutos = payload.get('itens') if isinstance(payload.get('itens'), list) else []
    itens_limpos = []
    for it in itens_brutos[:MAX_ITENS_RASCUNHO]:
        if not isinstance(it, dict):
            continue
        comps = [
            {
                'adicional_id': _limpar_texto_rascunho(c.get('adicional_id'), 80),
                'lado': _limpar_texto_rascunho(c.get('lado'), 40),
                'descricao': _limpar_texto_rascunho(c.get('descricao'), 160),
                'medida': _limpar_texto_rascunho(c.get('medida'), 32),
                'largura': _limpar_texto_rascunho(c.get('largura'), 32),
            }
            for c in (it.get('complementos') if isinstance(it.get('complementos'), list) else [])[:50]
            if isinstance(c, dict)
        ]
        acabs = [
            {
                'acabamento_id': _limpar_texto_rascunho(a.get('acabamento_id'), 80),
                'lado': _limpar_texto_rascunho(a.get('lado'), 40),
                'descricao': _limpar_texto_rascunho(a.get('descricao'), 160),
                'medida': _limpar_texto_rascunho(a.get('medida'), 32),
                'largura_m': _limpar_texto_rascunho(a.get('largura_m'), 32),
                'auxiliar': bool(a.get('auxiliar')),
            }
            for a in (it.get('acabamentos') if isinstance(it.get('acabamentos'), list) else [])[:50]
            if isinstance(a, dict)
        ]
        itens_limpos.append({
            'descricao': _limpar_texto_rascunho(it.get('descricao'), 200),
            'ambiente': _limpar_texto_rascunho(it.get('ambiente'), 100),
            'material_id': _limpar_texto_rascunho(it.get('material_id'), 80),
            'comprimento': _limpar_texto_rascunho(it.get('comprimento'), 32),
            'largura': _limpar_texto_rascunho(it.get('largura'), 32),
            'observacao_item': _limpar_texto_rascunho(it.get('observacao_item'), 300),
            'quantidade_pecas': _limpar_texto_rascunho(it.get('quantidade_pecas'), 16) or '1',
            'complementos': comps,
            'acabamentos': acabs,
        })
    try:
        total_estimado = round(max(0.0, float(payload.get('total_estimado') or 0)), 2)
    except (ValueError, TypeError):
        total_estimado = 0.0
    agora = datetime.now().isoformat(timespec='seconds')
    cliente_id = _limpar_texto_rascunho(payload.get('cliente_id'), 80)
    cliente_obj = next((c for c in banco_clientes if c.get('id') == cliente_id), None)
    registro = {
        'id': rid,
        'vendedor_id': uid,
        'cliente_id': cliente_id,
        'cliente_nome': cliente_obj['nome'] if cliente_obj else _limpar_texto_rascunho(payload.get('cliente_nome'), 160),
        'busca_cliente': _limpar_texto_rascunho(payload.get('busca_cliente'), 120),
        'forma_pagamento_id': _limpar_texto_rascunho(payload.get('forma_pagamento_id'), 80),
        'entrada_valor': _limpar_texto_rascunho(payload.get('entrada_valor'), 32) or '0',
        'prazo_entrega_dias': _limpar_texto_rascunho(payload.get('prazo_entrega_dias'), 16) or '6',
        'desconto_percentual': _limpar_texto_rascunho(payload.get('desconto_percentual'), 16) or '0',
        'gordura_percentual': _limpar_texto_rascunho(payload.get('gordura_percentual'), 16) or '0',
        'observacoes': _limpar_texto_rascunho(payload.get('observacoes'), 1000),
        'orcamento_numero': _limpar_texto_rascunho(payload.get('orcamento_numero'), 64),
        'total_estimado': total_estimado,
        'qtd_pecas': len(itens_limpos),
        'itens': itens_limpos,
        'atualizado_em': agora,
    }
    atuais = [r for r in listar_rascunhos_vendedor(usuario) if r.get('id') != rid]
    atuais.insert(0, registro)
    banco_rascunhos_orcamento[uid] = atuais[:MAX_RASCUNHOS_POR_VENDEDOR]
    dados_geral["rascunhos_orcamento"] = banco_rascunhos_orcamento
    salvar_dados()
    return registro

def excluir_rascunho_vendedor(usuario, rascunho_id):
    if not usuario or not rascunho_id:
        return False
    uid = str(usuario.get('id', ''))
    rid = _limpar_texto_rascunho(rascunho_id, 64)
    atuais = listar_rascunhos_vendedor(usuario)
    novos = [r for r in atuais if r.get('id') != rid]
    if len(novos) == len(atuais):
        return False
    if novos:
        banco_rascunhos_orcamento[uid] = novos
    else:
        banco_rascunhos_orcamento.pop(uid, None)
    dados_geral["rascunhos_orcamento"] = banco_rascunhos_orcamento
    salvar_dados()
    return True

def calcular_correcao(orcamento):
    """Refaz os totais a partir das partes já salvas (preços da época). Retorna None se estiver certo."""
    itens, mudou = [], False
    fator = 1 + float(orcamento.get('gordura_percentual', 0) or 0) / 100
    for original in orcamento.get('itens') or []:
        item = dict(original)
        if 'valor_material' in item:
            correto = (float(item['valor_material']) + float(item.get('valor_linear_principal', 0))
                       + sum(float(c.get('valor_total', 0)) for c in item.get('complementos', []))
                       + sum(float(a.get('valor_total', 0)) for a in item.get('acabamentos', [])))
            # O erro antigo só somava a mais; diferença negativa não é corrigida automaticamente.
            if float(item.get('valor_total', 0)) - correto > 0.01:
                item['valor_total'], mudou = correto, True
        item['valor_total_com_gordura'] = round(float(item.get('valor_total', 0)) * fator, 2)
        itens.append(item)
    if not mudou:
        return None
    subtotal = round(sum(i['valor_total_com_gordura'] for i in itens), 2)
    desconto = round(subtotal * float(orcamento.get('desconto_percentual', 0) or 0) / 100, 2)
    total = round(subtotal - desconto, 2)
    entrada = float(orcamento.get('entrada_valor', 0) or 0)
    parcelas = [dict(p) for p in orcamento.get('parcelas_previstas', [])]
    for parcela in parcelas:
        if parcela.get('etapa') == 'Entrega do material':
            parcela['valor'] = round(total - entrada, 2)
    return {
        'itens': itens,
        'subtotal_itens': round(sum(float(i.get('valor_total', 0)) for i in itens), 2),
        'subtotal_com_gordura': subtotal,
        'desconto_valor': desconto,
        'valor_total': total,
        'entrada_percentual': round(entrada * 100 / total, 2) if total else 0,
        'parcelas_previstas': parcelas,
    }

def orcamentos_com_erro():
    encontrados = []
    for orcamento in banco_orcamentos:
        try:
            novo = calcular_correcao(orcamento)
            if novo:
                encontrados.append((orcamento, novo))
        except (ValueError, TypeError, AttributeError, KeyError) as erro:
            print(f"⚠️ Não foi possível conferir o orçamento {orcamento.get('numero')}: {erro}", flush=True)
    return encontrados

def fazer_backup():
    if not armazenamento:
        return False
    try:
        armazenamento.backup(dados_geral, datetime.now().strftime('%Y%m%d_%H%M%S') + '_correcao')
        return True
    except Exception as erro:
        print(f"❌ Erro ao criar backup: {erro}", flush=True)
        return False

def validar_backup(dados):
    """Impede restaurar um arquivo errado ou que deixe o sistema sem administrador."""
    if not isinstance(dados, dict):
        raise ValueError('Este arquivo não é um backup do sistema.')
    for chave in ESTRUTURA_PADRAO:
        # listas vazias podem não existir em backups antigos, mas estas três são obrigatórias
        if chave in ('clientes', 'orcamentos', 'usuarios') and chave not in dados:
            raise ValueError(f'O backup não contém "{chave}".')
        lista = dados.get(chave, [])
        if not isinstance(lista, list) or not all(isinstance(r, dict) for r in lista):
            raise ValueError(f'A parte "{chave}" do backup está danificada.')
    if not any(u.get('administrador') and u.get('ativo', True) and u.get('senha_hash') for u in dados['usuarios']):
        raise ValueError('O backup não tem um administrador ativo.')

def restaurar_dados(novo, usuario, origem):
    validar_backup(novo)
    if not armazenamento:
        raise ValueError('Sem conexão com o Firebase.')
    # Antes de substituir, guarda o estado atual para poder desfazer.
    armazenamento.backup(dados_geral, datetime.now().strftime('%Y%m%d_%H%M%S') + '_antes_restauracao')
    for chave in set(dados_geral) | set(novo) | set(ESTRUTURA_PADRAO):
        if chave in ESTRUTURA_PADRAO or isinstance(dados_geral.get(chave), list):
            # altera a lista no lugar, porque o resto do sistema aponta para ela
            dados_geral.setdefault(chave, [])[:] = novo.get(chave, [])
        elif chave in novo:
            dados_geral[chave] = novo[chave]
        else:
            dados_geral.pop(chave)
    armazenamento.redefinir_ordem()
    registrar_auditoria(usuario, 'restaurou backup', 'sistema', origem)

def renderizar_restauracao(usuario):
    ids = armazenamento.listar_backups() if armazenamento else []
    opcoes = ''.join(f"<option value='{escape(i)}'>{escape(i)}</option>" for i in ids)
    conteudo = f"""<h2>Restaurar backup</h2>
    <div class='panel'><p><b>Atenção:</b> os dados atuais serão substituídos. Tudo que foi feito depois do backup escolhido sai do sistema.
    Uma cópia do estado atual é salva antes, com o final "antes_restauracao". Faça isso com ninguém usando o sistema.</p>
    <form method='post' action='/restaurar' id='form-restaurar'>
      <label>Backup salvo no Firebase</label><select name='backup'><option value=''>Escolha...</option>{opcoes}</select>
      <label>Ou um arquivo baixado no computador (.json)</label><input type='file' id='arquivo' accept='.json'>
      <textarea name='conteudo' hidden></textarea>
      <label>Digite RESTAURAR para confirmar</label><input name='confirmacao' autocomplete='off' required>
      <p><button type='submit'>Restaurar</button></p>
    </form></div>
    <script>
    document.getElementById('arquivo').addEventListener('change', async e => {{
        const arquivo = e.target.files[0];
        document.querySelector('[name=conteudo]').value = arquivo ? await arquivo.text() : '';
    }});
    </script>"""
    return pagina_base('/historico', conteudo, usuario)

def corrigir_orcamentos(usuario):
    for orcamento, novo in orcamentos_com_erro():
        anterior = float(orcamento.get('valor_total', 0))
        orcamento.update(novo)
        orcamento['revisao'] = int(orcamento.get('revisao', 0) or 0) + 1
        orcamento['revisado_por'] = usuario['nome']
        orcamento['revisado_em'] = datetime.now().isoformat(timespec='seconds')
        registrar_auditoria(usuario, 'corrigiu cálculo', 'orçamento', orcamento.get('numero'),
                            f"de {moeda(anterior)} para {moeda(novo['valor_total'])}")

def renderizar_correcao(usuario):
    linhas = ''.join(
        f"<tr><td>{escape(numero_orcamento_exibicao(o))}</td><td>{escape(o.get('cliente_nome', ''))}</td>"
        f"<td>{escape(o.get('status', ''))}</td><td>{moeda(o.get('valor_total', 0))}</td><td><b>{moeda(n['valor_total'])}</b></td>"
        f"<td>{'Entrada maior que o novo total' if float(o.get('entrada_valor', 0) or 0) > n['valor_total'] else ''}</td></tr>"
        for o, n in orcamentos_com_erro())
    tabela = (
        "<table><tr><th>Número</th><th>Cliente</th><th>Status</th><th>Salvo</th><th>Correto</th><th>Atenção</th></tr>"
        f"{linhas}</table><form method='post' action='/corrigir_orcamentos'>"
        "<p><button type='submit'>Fazer backup e corrigir todos</button></p></form>"
    ) if linhas else "<p>Nenhum orçamento com diferença.</p>"
    return pagina_base('/historico', f"<h2>Correção de orçamentos</h2><div class='panel' style='overflow-x:auto'>{tabela}</div>"
                       "<p><a href='/backup' download>Baixar cópia completa dos dados</a> (guarde em local seguro: contém dados de clientes).</p><p><a href='/restaurar'>Restaurar um backup</a></p>", usuario)

SESSOES = {}
NUMEROS_ORCAMENTO_RESERVADOS = set()
BLOQUEIO_NUMEROS_ORCAMENTO = threading.Lock()

ABAS = {
    '/orcamentos': 'Orçamentos',
    '/clientes': 'Clientes',
    '/historico': 'Histórico',
    '/materiais': 'Materiais',
    '/financeiro': 'Financeiro',
    '/funcionarios': 'Funcionários',
    '/gerencial': 'Modelo do PDF',
    '/plano': 'Plano de corte',
}

MODELO_PDF_PADRAO = {
    'cor_principal': '#101a2b',
    'cor_total': '#d8eaf5',
    'titulo_orcamento': 'ORÇAMENTO',
    'titulo_pedido': 'PEDIDO',
    'texto_liberacao': 'Liberação do pedido mediante a confirmação do pagamento.',
    'condicoes': [
        '1 - Mármores e granitos estão sujeitos a variações naturais de tonalidades e cores.',
        '2 - Pedidos mediante projeto podem sofrer alterações após medição local.',
        '3 - A conferência deve ser feita no ato da entrega; reclamações posteriores não serão aceitas.',
        '4 - A instalação dos materiais não está inclusa, sendo responsabilidade do comprador.',
        '5 - A marmoraria não faz rejuntamento.',
        '6 - Algumas peças deverão ser ajustadas no local pelo responsável instalador.',
        '7 - A empresa não trabalha com instalação de pedras.',
        '8 - Frete por conta do cliente - não incluso no valor da marmoraria.',
    ],
    'acessorios': [
        'Cubas, lixeiras, calha úmida, torre de tomadas e manual de churrasqueiras ou cooktop.',
        'Porcelanatos deverão ser entregues na marmoraria pelo cliente ou responsável pela obra.',
    ],
    'obra': ['Caso a obra necessite de acabamento em esquadria na bancada ou fechamentos, deverá ser agendado.'],
    'confirmacao': 'Confirmo que li as informações acima e concordo com a execução do serviço.',
    'empresa': 'CATALÃO MÁRMORES E GRANITOS',
    'cnpj': 'CNPJ: 10.446.296/0001-22',
}

def modelo_pdf():
    salvo = dados_geral.get('modelo_pdf') or {}
    return {**MODELO_PDF_PADRAO, **{chave: valor for chave, valor in salvo.items() if chave in MODELO_PDF_PADRAO and valor not in ('', [])}}

def cor_hex_rgb(cor):
    return tuple(int(cor[posicao:posicao + 2], 16) / 255 for posicao in (1, 3, 5))

def novo_id(prefixo):
    return f'{prefixo}-{uuid.uuid4().hex[:10].upper()}'

def novo_numero_orcamento(data=None):
    sufixo = (data or datetime.now()).strftime('.%d.%m.%y')
    with BLOQUEIO_NUMEROS_ORCAMENTO:
        existentes = [str(item.get('numero', '')) for item in banco_orcamentos]
        existentes.extend(NUMEROS_ORCAMENTO_RESERVADOS)
        partes = [numero.split('.') for numero in existentes]
        sequencias = [int(partes_numero[0]) for partes_numero in partes if len(partes_numero) == 4 and len(partes_numero[0]) >= 4 and partes_numero[0].isdigit() and all(len(parte) == 2 and parte.isdigit() for parte in partes_numero[1:])]
        numero = f'{max(sequencias, default=0) + 1:04d}{sufixo}'
        NUMEROS_ORCAMENTO_RESERVADOS.add(numero)
        return numero

def numero_orcamento_exibicao(orcamento):
    numero = str(orcamento.get('numero') or '')
    revisao = int(orcamento.get('revisao', 0) or 0)
    return f'{numero}.R{revisao}' if revisao > 0 else numero

def nome_pdf_orcamento(orcamento):
    nome = str(orcamento.get('cliente_nome') or 'Cliente')
    nome = ''.join(caractere if caractere.isalnum() or caractere in ' -_.' else ' ' for caractere in nome)
    nome = ' '.join(nome.split()).strip(' .')[:100] or 'Cliente'
    numero = ''.join(caractere for caractere in numero_orcamento_exibicao(orcamento) if caractere.isalnum() or caractere in '-_.')
    return f'{nome} - {numero}.pdf'

def criar_hash_senha(senha, salt=None):
    salt = salt or secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac('sha256', senha.encode('utf-8'), bytes.fromhex(salt), 310000)
    return f'{salt}${digest.hex()}'

def validar_senha(senha, senha_hash):
    try:
        salt, digest = senha_hash.split('$', 1)
    except (AttributeError, ValueError):
        return False
    calculado = criar_hash_senha(senha, salt).split('$', 1)[1]
    return hmac.compare_digest(calculado, digest)

def registrar_auditoria(usuario, acao, entidade, entidade_id, detalhes=''):
    banco_auditoria.append({
        'id': novo_id('AUD'),
        'data_hora': datetime.now().isoformat(timespec='seconds'),
        'usuario_id': usuario.get('id') if usuario else None,
        'usuario_nome': usuario.get('nome', 'Sistema') if usuario else 'Sistema',
        'acao': acao,
        'entidade': entidade,
        'entidade_id': str(entidade_id),
        'detalhes': str(detalhes)[:500],
    })
    salvar_dados()

def usuario_da_requisicao(handler):
    cookies = SimpleCookie()
    try:
        cookies.load(handler.headers.get('Cookie', ''))
    except Exception:
        return None
    cookie = cookies.get('sessao')
    usuario_id = SESSOES.get(cookie.value) if cookie else None
    return next((usuario for usuario in banco_usuarios if usuario.get('id') == usuario_id), None)

def pode_acessar(usuario, rota, escrever=False):
    if not usuario:
        return False
    if rota == '/inicio':
        return not escrever
    if usuario.get('administrador'):
        return True
    nivel = usuario.get('permissoes', {}).get(rota, 'nenhum')
    return nivel == 'editar' if escrever else nivel in ('visualizar', 'editar')

def redirecionar(handler, local, limpar_sessao=False):
    handler.send_response(303)
    handler.send_header('Location', local)
    if limpar_sessao:
        handler.send_header('Set-Cookie', 'sessao=; HttpOnly; SameSite=Lax; Path=/; Max-Age=0')
    handler.end_headers()

def moeda(valor):
    return "R$ " + f"{float(valor):,.2f}".translate(str.maketrans(",.", ".,"))

def preco_m2_acabamento(acabamento):
    base_id = acabamento.get('material_base_id')
    if base_id == '__peca__':
        return 0.0
    if acabamento.get('unidade') == 'm² + linear' or (acabamento.get('tipo') == 'adicional' and base_id):
        base = next((m for m in banco_materiais if m.get('id') == base_id and m.get('ativo', True)), None)
        if base:
            return float(base.get('preco_unitario', 0))
    return float(acabamento.get('preco_unitario', 0))

def preco_material_exibicao(material):
    unidade = material.get('unidade', 'm²')
    base_id = material.get('material_base_id', '')
    usa_peca = base_id == '__peca__'
    preco = moeda(preco_m2_acabamento(material))
    if unidade == 'm² + linear':
        parte_m2 = "m² da peça" if usa_peca else f"{preco}/m²"
        return f"{parte_m2} (faixa {float(material.get('largura_m', 0)):.2f} m) + {moeda(material.get('preco_linear', 0))}/m"
    if unidade == 'm²' and usa_peca:
        return "m² da peça"
    sufixo = {'m²': '/m²', 'metro linear': '/m', 'unidade': '/un.'}.get(unidade, '')
    return f'{preco}{sufixo}'

@lru_cache(maxsize=1)
def carregar_logo_pdf():
    """Recorta e reduz o logo uma única vez; os próximos PDFs usam o resultado guardado."""
    if not os.path.isfile(LOGO_FILE):
        return None
    try:
        from PIL import Image
        with Image.open(LOGO_FILE) as original:
            imagem = original.convert('RGBA')
        largura, altura = imagem.size
        imagem = imagem.crop((round(largura * 0.04), round(altura * 0.24), round(largura * 0.98), round(altura * 0.69)))
        fundo = Image.new('RGBA', imagem.size, 'white')
        fundo.alpha_composite(imagem)
        final = fundo.convert('RGB')
        final.thumbnail((700, 700))  # suficiente para o tamanho impresso no cabeçalho
        saida = BytesIO()
        final.save(saida, 'PNG')
        return final.width, final.height, final.tobytes(), saida.getvalue()
    except Exception:
        traceback.print_exc()
        return None

def gerar_pdf_orcamento(orcamento):
    nome_arquivo = nome_pdf_orcamento(orcamento)
    caminho = os.path.join(PDF_DIR, nome_arquivo)

    from reportlab.lib import colors
    from reportlab.lib.enums import TA_CENTER, TA_LEFT, TA_RIGHT
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.lib.utils import ImageReader
    from reportlab.platypus import KeepTogether, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
    from io import BytesIO

    largura_pagina, altura_pagina = A4
    margem = 35
    largura_tabela = largura_pagina - margem * 2
    modelo = modelo_pdf()
    azul_escuro = colors.HexColor(modelo['cor_principal'])
    azul_total = colors.HexColor(modelo['cor_total'])
    cinza_linha = colors.HexColor('#9da7b1')
    cinza_claro = colors.HexColor('#f5f7f9')
    p_styles = getSampleStyleSheet()
    logo_pdf = carregar_logo_pdf()
    texto = ParagraphStyle('TextoOrcamento', parent=p_styles['BodyText'], fontName='Helvetica', fontSize=8.5, leading=11, textColor=colors.black, spaceAfter=0)
    texto_centro = ParagraphStyle('TextoCentro', parent=texto, alignment=TA_CENTER)
    texto_direita = ParagraphStyle('TextoDireita', parent=texto, alignment=TA_RIGHT)
    valor_negrito = ParagraphStyle('ValorNegrito', parent=texto_direita, fontName='Helvetica-Bold', fontSize=9.5)
    titulo_secao = ParagraphStyle('TituloSecao', parent=texto_centro, fontName='Helvetica-Bold', fontSize=8.5, leading=10, textColor=colors.white)
    texto_condicao = ParagraphStyle('TextoCondicao', parent=texto, fontSize=7.6, leading=9.2)
    texto_assinatura = ParagraphStyle('TextoAssinatura', parent=texto_centro, fontName='Helvetica-Bold', fontSize=9)

    cliente = next((item for item in banco_clientes if item.get('id') == orcamento.get('cliente_id')), {})
    telefone = cliente.get('telefone') or orcamento.get('cliente_telefone') or '-'
    endereco = cliente.get('cidade') or orcamento.get('cliente_endereco') or '-'
    data_pedido = orcamento.get('data', '')
    try:
        data_pedido = datetime.strptime(data_pedido, '%Y-%m-%d').strftime('%d/%m/%Y')
    except ValueError:
        pass

    def paragrafo(valor, estilo=texto):
        return Paragraph(escape(str(valor or '-')).replace('\n', '<br/>'), estilo)

    def desenhar_cabecalho(can, doc):
        can.saveState()
        x = margem
        topo = altura_pagina - 28
        can.setStrokeColor(azul_escuro)
        can.setLineWidth(1)
        if logo_pdf:
            can.drawImage(ImageReader(BytesIO(logo_pdf[3])), x, topo - 42, width=139, height=40, preserveAspectRatio=True, anchor='sw')
        else:
            can.rect(x, topo - 31, largura_tabela, 31, stroke=1, fill=0)
            can.setStrokeColor(colors.HexColor('#d9ae32'))
            can.setLineWidth(2.5)
            simbolo_x = largura_pagina / 2 - 27
            for deslocamento in range(4):
                can.line(simbolo_x + deslocamento * 7, topo - 23, simbolo_x + 13 + deslocamento * 7, topo - 5)
        can.setFillColor(azul_escuro)
        can.rect(x, topo - 59, largura_tabela, 15, stroke=1, fill=1)
        can.setFillColor(colors.white)
        can.setFont('Helvetica-Bold', 9)
        titulo_documento = modelo['titulo_pedido'] if orcamento.get('aprovado') or orcamento.get('status') in ('Aprovado', 'Em produção', 'Concluído', 'Vendido') else modelo['titulo_orcamento']
        can.drawCentredString(largura_pagina / 2, topo - 55, titulo_documento)
        can.setFillColor(colors.black)
        can.setFont('Helvetica', 7)
        can.drawRightString(largura_pagina - margem, 18, f'Página {doc.page}')
        can.restoreState()

    story = [Spacer(1, 1 * mm)]
    rotulo_numero = 'Nº PEDIDO:' if orcamento.get('aprovado') or orcamento.get('status') in ('Aprovado', 'Em produção', 'Concluído', 'Vendido') else 'Nº ORÇAMENTO:'
    dados_cliente = [
        ['Cliente:', paragrafo(orcamento.get('cliente_nome'), texto), 'Telefone:', paragrafo(telefone, texto)],
        ['Endereço:', paragrafo(endereco, texto), rotulo_numero, Paragraph(f"<b>{escape(numero_orcamento_exibicao(orcamento) or '-')}</b>", texto)],
        ['Vendedor:', paragrafo(orcamento.get('vendedor') or '-', texto), 'Data:', paragrafo(data_pedido, texto)],
    ]
    tabela_cliente = Table(dados_cliente, colWidths=[58, 215, 75, largura_tabela - 348])
    tabela_cliente.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (0, -1), azul_escuro),
        ('BACKGROUND', (2, 0), (2, -1), azul_escuro),
        ('TEXTCOLOR', (0, 0), (0, -1), colors.white),
        ('TEXTCOLOR', (2, 0), (2, -1), colors.white),
        ('FONTNAME', (0, 0), (0, -1), 'Helvetica-Bold'),
        ('FONTNAME', (2, 0), (2, -1), 'Helvetica-Bold'),
        ('FONTSIZE', (0, 0), (-1, -1), 8),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('GRID', (0, 0), (-1, -1), 0.7, azul_escuro),
        ('LEFTPADDING', (0, 0), (-1, -1), 5),
        ('RIGHTPADDING', (0, 0), (-1, -1), 5),
        ('TOPPADDING', (0, 0), (-1, -1), 5),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 5),
    ]))
    story.extend([tabela_cliente, Spacer(1, 5 * mm)])

    itens = orcamento.get('itens') or [{
        'descricao': orcamento.get('material_nome', 'Material'),
        'material_nome': orcamento.get('material_nome', 'Material'),
        'comprimento': orcamento.get('largura', 0),
        'largura': orcamento.get('altura', 0),
        'area_m2': float(orcamento.get('quantidade', 0)) if orcamento.get('unidade') == 'm²' else 0,
        'preco_material_m2': float(orcamento.get('valor_total', 0)) / max(float(orcamento.get('quantidade', 1)), 1),
        'valor_material': float(orcamento.get('valor_total', 0)),
        'acabamentos': [],
        'valor_total': float(orcamento.get('valor_total', 0)),
    }]
    linhas_itens = [[
        paragrafo('QUANT.', titulo_secao),
        paragrafo('DESCRIÇÃO / COMPOSIÇÃO', titulo_secao),
        paragrafo('MATERIAL / ACABAMENTO', titulo_secao),
        paragrafo('VALOR', titulo_secao),
    ]]
    # A gordura é interna e sem limite de 100%: distribuímos proporcionalmente com fechamento exato ao centavo
    # em todos os itens, componentes e preços unitários, para que nenhuma conta deixe dúvida no cliente.
    fator_gordura = 1 + float(orcamento.get('gordura_percentual', 0) or 0) / 100

    def distribuir_centavos(total_alvo, valores_base):
        total_centavos = int(round(float(total_alvo or 0) * 100))
        bases = [max(0.0, float(v or 0)) for v in valores_base]
        if not bases:
            return []
        soma_base = sum(bases)
        if soma_base <= 0:
            return [0.0 for _ in bases]
        cotas_exatas = [total_centavos * (b / soma_base) for b in bases]
        pisos = [int(c) for c in cotas_exatas]
        restante = total_centavos - sum(pisos)
        if restante > 0:
            ordem = sorted(range(len(bases)), key=lambda i: (cotas_exatas[i] - pisos[i], bases[i]), reverse=True)
            for idx in ordem[:restante]:
                pisos[idx] += 1
        elif restante < 0:
            ordem = sorted(range(len(bases)), key=lambda i: (cotas_exatas[i] - pisos[i], -bases[i]))
            for idx in ordem[:-restante]:
                pisos[idx] -= 1
        return [p / 100.0 for p in pisos]

    subtotal_alvo_pdf = round(float(orcamento.get('subtotal_com_gordura', orcamento.get('subtotal_itens', orcamento['valor_total'])) or 0), 2)
    totais_itens_base = [float(it.get('valor_total_com_gordura', it.get('valor_total', 0)) or 0) for it in itens]
    totais_itens_exibidos = distribuir_centavos(subtotal_alvo_pdf, totais_itens_base) if abs(sum(totais_itens_base) - subtotal_alvo_pdf) > 0.005 else [round(v, 2) for v in totais_itens_base]

    def preco(valor):
        return moeda(float(valor or 0) * fator_gordura)

    def preco_unit(valor_distribuido, qtd_total, fallback_unit):
        if qtd_total and qtd_total > 0 and valor_distribuido > 0:
            return moeda(valor_distribuido / qtd_total)
        return preco(fallback_unit)

    for indice_pdf, item in enumerate(itens):
        comprimento = float(item.get('comprimento', 0) or 0)
        largura = float(item.get('largura', 0) or 0)
        area = float(item.get('area_m2', comprimento * largura) or 0)
        quantidade_pecas = int(item.get('quantidade_pecas', 1) or 1)
        complementos = item.get('complementos') or []
        acabamentos_item = item.get('acabamentos') or []
        item_total_exibido = totais_itens_exibidos[indice_pdf] if indice_pdf < len(totais_itens_exibidos) else round(float(item.get('valor_total_com_gordura', item.get('valor_total', 0)) or 0), 2)

        # Distribui o valor final da peça proporcionalmente entre cada componente, batendo centavo por centavo.
        bases_comp_item = [float(item.get('valor_material', 0) or 0)]
        tem_linear_principal = item.get('unidade_principal') == 'm² + linear'
        if tem_linear_principal:
            bases_comp_item.append(float(item.get('valor_linear_principal', 0) or 0))
        for comp in complementos:
            bases_comp_item.append(float(comp.get('valor_total', 0) or 0))
        for acabamento in acabamentos_item:
            if acabamento.get('unidade', 'metro linear') == 'm² + linear':
                bases_comp_item.append(float(acabamento.get('valor_m2', 0) or 0))
                bases_comp_item.append(float(acabamento.get('valor_linear', 0) or 0))
            else:
                bases_comp_item.append(float(acabamento.get('valor_total', 0) or 0))
        partes_dist = distribuir_centavos(item_total_exibido, bases_comp_item)
        cursor = 0
        valor_mat_dist = partes_dist[cursor]; cursor += 1
        valor_lin_dist = 0.0
        if tem_linear_principal:
            valor_lin_dist = partes_dist[cursor]; cursor += 1
        comps_dist = []
        for _ in complementos:
            comps_dist.append(partes_dist[cursor]); cursor += 1
        acabs_dist = []
        for acabamento in acabamentos_item:
            if acabamento.get('unidade', 'metro linear') == 'm² + linear':
                v_m2_d = partes_dist[cursor]; cursor += 1
                v_lin_d = partes_dist[cursor]; cursor += 1
                acabs_dist.append((v_m2_d, v_lin_d))
            else:
                acabs_dist.append(partes_dist[cursor]); cursor += 1

        descricao = f"<b>{escape(str(item.get('descricao', 'Item')))}</b>"
        descricao += f"<br/>Quantidade de peças iguais: {quantidade_pecas}"
        descricao += f"<br/>Área: {area:.2f} m² x {quantidade_pecas} = {area * quantidade_pecas:.2f} m²"
        if comprimento and largura:
            descricao += f"<br/>Medidas: {comprimento:.2f} m x {largura:.2f} m"
        if complementos:
            descricao += "<br/><b>Adicionais da peça:</b>"
            for comp in complementos:
                c_unidade = comp.get('unidade', 'm²')
                c_nome = str(comp.get('nome', 'Adicional'))
                c_detalhe = str(comp.get('descricao', '')).strip()
                c_rotulo = f"{c_nome} ({c_detalhe})" if c_detalhe and c_detalhe.casefold() != c_nome.casefold() else c_nome
                c_comp = float(comp.get('comprimento', 0) or 0)
                c_larg = float(comp.get('largura', 0) or 0)
                c_area = float(comp.get('area_m2', c_comp * c_larg) or 0)
                if c_unidade == 'unidade':
                    descricao += f"<br/>• {escape(c_rotulo)}: {c_comp:g} un. x {quantidade_pecas} = {c_comp * quantidade_pecas:g} un."
                elif c_unidade == 'metro linear':
                    descricao += f"<br/>• {escape(c_rotulo)}: {c_comp:.2f} m x {quantidade_pecas} = {c_comp * quantidade_pecas:.2f} m"
                else:
                    descricao += f"<br/>• {escape(c_rotulo)}: {c_comp:.2f} m x {c_larg:.2f} m ({c_area * quantidade_pecas:.2f} m²)"
        if item.get('ambiente'):
            descricao += f"<br/>Ambiente: {escape(str(item['ambiente']))}"
        if item.get('observacao_item'):
            descricao += f"<br/>Obs. da peça: {escape(str(item['observacao_item']))}"

        area_total_item = area * quantidade_pecas
        comp_total_item = comprimento * quantidade_pecas
        componentes = [
            f"<b>Material:</b> {escape(str(item.get('material_nome', 'Material')))}",
            f"<b>Valor m²:</b> {preco_unit(valor_mat_dist, area_total_item, item.get('preco_material_m2', 0))}",
        ]
        if tem_linear_principal:
            componentes = [f"<b>Acabamento principal:</b> {escape(str(item.get('material_nome', 'Acabamento')))}"]
            if item.get('material_base_nome'):
                componentes.append(f"<b>Material base:</b> {escape(str(item['material_base_nome']))}")
            componentes.extend([
                f"Área: {area:.2f} m² por peça x {quantidade_pecas} = {area_total_item:.2f} m² x {preco_unit(valor_mat_dist, area_total_item, item.get('preco_material_m2', 0))}/m² = {moeda(valor_mat_dist)}",
                f"Linear: {comprimento:.2f} m por peça x {quantidade_pecas} = {comp_total_item:.2f} m x {preco_unit(valor_lin_dist, comp_total_item, item.get('preco_linear_principal', 0))}/m = {moeda(valor_lin_dist)}",
            ])
        elif complementos or acabamentos_item:
            componentes.append(
                f"<b>Peça principal:</b> {area:.2f} m² x {quantidade_pecas} = {area_total_item:.2f} m² - {moeda(valor_mat_dist)}"
            )
        for comp, val_comp_dist in zip(complementos, comps_dist):
            c_unidade = comp.get('unidade', 'm²')
            c_nome_raw = str(comp.get('nome', 'Adicional'))
            c_detalhe_raw = str(comp.get('descricao', '')).strip()
            c_rotulo = f"+ {escape(c_nome_raw)}" + (
                f" - {escape(c_detalhe_raw)}" if c_detalhe_raw and c_detalhe_raw.casefold() != c_nome_raw.casefold() else ""
            )
            c_comp = float(comp.get('comprimento', 0) or 0)
            c_area = float(comp.get('area_m2', 0) or 0)
            c_mat = escape(str(comp.get('material_nome', '')))
            c_preco = float(comp.get('preco_material_m2', 0) or 0)
            c_preco_lin = float(comp.get('preco_linear', 0) or 0)
            if c_unidade == 'unidade':
                qtd_c_tot = c_comp * quantidade_pecas
                componentes.append(
                    f"<b>{c_rotulo}:</b> {qtd_c_tot:g} un. ({preco_unit(val_comp_dist, qtd_c_tot, c_preco)}/un.) - {moeda(val_comp_dist)}"
                )
            elif c_unidade == 'metro linear':
                comp_c_tot = c_comp * quantidade_pecas
                componentes.append(
                    f"<b>{c_rotulo}:</b> {comp_c_tot:.2f} m ({preco_unit(val_comp_dist, comp_c_tot, c_preco)}/m) - {moeda(val_comp_dist)}"
                )
            elif c_unidade == 'm² + linear':
                area_c_tot = c_area * quantidade_pecas
                comp_c_tot = c_comp * quantidade_pecas
                c_m2_dist, c_lin_dist = distribuir_centavos(val_comp_dist, [comp.get('valor_m2', 0), comp.get('valor_linear', 0)])
                detalhe_mat = f"{c_mat} - " if not comp.get('mesmo_material', True) and c_mat else ""
                componentes.append(
                    f"<b>{c_rotulo}:</b> {detalhe_mat}{area_c_tot:.2f} m² ({preco_unit(c_m2_dist, area_c_tot, c_preco)}/m²) + "
                    f"{comp_c_tot:.2f} m ({preco_unit(c_lin_dist, comp_c_tot, c_preco_lin)}/m) - {moeda(val_comp_dist)}"
                )
            else:
                area_c_tot = c_area * quantidade_pecas
                detalhe_mat = f"{c_mat} - " if not comp.get('mesmo_material', True) and c_mat else ""
                componentes.append(
                    f"<b>{c_rotulo}:</b> {detalhe_mat}{area_c_tot:.2f} m² ({preco_unit(val_comp_dist, area_c_tot, c_preco)}/m²) - {moeda(val_comp_dist)}"
                )

        acabamento_principal = ''
        for acabamento, val_acab_dist in zip(acabamentos_item, acabs_dist):
            unidade = acabamento.get('unidade', 'metro linear')
            nome_acabamento = str(acabamento.get('nome', 'Serviço'))
            if acabamento.get('auxiliar') and acabamento_principal:
                rotulo = f"Auxiliar de {acabamento_principal}: {nome_acabamento}"
            else:
                acabamento_principal = nome_acabamento
                rotulo = f"Acabamento: {nome_acabamento}"
            if unidade == 'm² + linear':
                area_acabamento = float(acabamento.get('quantidade_m2', 0))
                linear_acabamento = float(acabamento.get('quantidade_linear', 0))
                v_m2_d, v_lin_d = val_acab_dist
                componentes.extend([
                    f"<b>{escape(rotulo)}</b> - {escape(str(acabamento.get('descricao', '')))}",
                    f"Área: {area_acabamento:.2f} m² por peça x {quantidade_pecas} = {area_acabamento * quantidade_pecas:.2f} m² ({moeda(v_m2_d)})",
                    f"Linear: {linear_acabamento:.2f} m por peça x {quantidade_pecas} = {linear_acabamento * quantidade_pecas:.2f} m ({moeda(v_lin_d)})",
                ])
            else:
                unidade_curta = {'m²': 'm²', 'metro linear': 'm', 'unidade': 'un.'}.get(unidade, unidade)
                medida_acabamento = float(acabamento.get('quantidade', 0))
                componentes.append(
                    f"<b>{escape(rotulo)}</b> - {escape(str(acabamento.get('descricao', '')))} "
                    f"({medida_acabamento:.2f} {escape(unidade_curta)} por peça x {quantidade_pecas} = {medida_acabamento * quantidade_pecas:.2f} {escape(unidade_curta)}) - {moeda(val_acab_dist)}"
                )
        linhas_itens.append([
            paragrafo(str(quantidade_pecas), texto_centro),
            Paragraph(descricao, texto),
            Paragraph('<br/>'.join(componentes), texto),
            paragrafo(moeda(item_total_exibido), valor_negrito),
        ])

    larguras_coluna = [40, 142, 260, largura_tabela - 442]
    tabela_itens = Table(linhas_itens, colWidths=larguras_coluna, repeatRows=1, hAlign='LEFT')
    tabela_itens.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), azul_escuro),
        ('TEXTCOLOR', (0, 0), (-1, 0), colors.white),
        ('GRID', (0, 0), (-1, -1), 0.6, cinza_linha),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('ALIGN', (0, 0), (0, -1), 'CENTER'),
        ('LEFTPADDING', (0, 0), (-1, -1), 5),
        ('RIGHTPADDING', (0, 0), (-1, -1), 5),
        ('TOPPADDING', (0, 0), (-1, -1), 7),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 7),
    ]))
    story.extend([tabela_itens, Spacer(1, 2 * mm)])

    linhas_totais = []
    if float(orcamento.get('desconto_valor', 0)) > 0:
        subtotal_pdf = orcamento.get('subtotal_com_gordura', orcamento.get('subtotal_itens', orcamento['valor_total']))
        linhas_totais.append([Paragraph('<b>SUBTOTAL:</b>', texto_direita), paragrafo(moeda(subtotal_pdf), valor_negrito)])
        linhas_totais.append([Paragraph(f"<b>DESCONTO {float(orcamento.get('desconto_percentual', 0)):g}%:</b>", texto_direita), paragrafo(f"-{moeda(orcamento['desconto_valor'])}", valor_negrito)])
    linhas_totais.append([Paragraph('<b>TOTAL:</b>', texto_direita), paragrafo(moeda(orcamento['valor_total']), valor_negrito)])
    total = Table(linhas_totais, colWidths=[largura_tabela - larguras_coluna[-1], larguras_coluna[-1]], hAlign='LEFT')
    estilo_totais = [
        ('BACKGROUND', (0, 0), (-1, -1), colors.HexColor('#f5f7f8')),
        ('BACKGROUND', (0, -1), (-1, -1), azul_total),
        ('BOX', (0, 0), (-1, -1), 0.5, cinza_linha),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('RIGHTPADDING', (0, 0), (0, -1), 16),
        ('TOPPADDING', (0, 0), (-1, -1), 6),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 6),
    ]
    if len(linhas_totais) > 1:
        estilo_totais.append(('LINEABOVE', (0, -1), (-1, -1), 0.5, cinza_linha))
    total.setStyle(TableStyle(estilo_totais))
    story.append(total)
    if str(orcamento.get('observacoes') or '').strip():
        observacoes = Table([[paragrafo(f"Observações gerais: {orcamento['observacoes']}", texto)]], colWidths=[largura_tabela], hAlign='LEFT')
        observacoes.setStyle(TableStyle([('BOX', (0, 0), (-1, -1), 0.7, azul_escuro), ('LEFTPADDING', (0, 0), (-1, -1), 5), ('RIGHTPADDING', (0, 0), (-1, -1), 5), ('TOPPADDING', (0, 0), (-1, -1), 6), ('BOTTOMPADDING', (0, 0), (-1, -1), 6)]))
        story.append(observacoes)
    story.append(Spacer(1, 5 * mm))

    def secao(texto_secao, linhas_secao):
        tabela = Table([[paragrafo(texto_secao, titulo_secao)]] + [[paragrafo(linha, texto_condicao)] for linha in linhas_secao], colWidths=[largura_tabela], repeatRows=1, hAlign='LEFT')
        tabela.setStyle(TableStyle([
            ('BACKGROUND', (0, 0), (0, 0), azul_escuro),
            ('BACKGROUND', (0, 1), (-1, -1), cinza_claro),
            ('BOX', (0, 0), (-1, -1), 0.7, azul_escuro),
            ('INNERGRID', (0, 1), (-1, -1), 0.45, cinza_linha),
            ('ALIGN', (0, 0), (0, 0), 'CENTER'),
            ('LEFTPADDING', (0, 0), (-1, -1), 5),
            ('RIGHTPADDING', (0, 0), (-1, -1), 5),
            ('TOPPADDING', (0, 0), (-1, -1), 3),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 3),
        ]))
        return tabela

    story.extend([
        Table([[Paragraph(f"Prazo de entrega: {int(orcamento.get('prazo_entrega_dias', 6))} dias", titulo_secao)], [paragrafo(modelo['texto_liberacao'], texto_condicao)]], colWidths=[largura_tabela], hAlign='LEFT', style=TableStyle([
            ('BACKGROUND', (0, 0), (0, 0), azul_escuro), ('BOX', (0, 0), (-1, -1), 0.7, azul_escuro),
            ('ALIGN', (0, 0), (-1, 0), 'CENTER'), ('LEFTPADDING', (0, 0), (-1, -1), 5),
            ('TOPPADDING', (0, 0), (-1, -1), 4), ('BOTTOMPADDING', (0, 0), (-1, -1), 4),
        ])),
        Spacer(1, 5 * mm),
        secao('CONDIÇÕES DE VENDA', modelo['condicoes']),
        Spacer(1, 4 * mm),
        secao('ACESSÓRIOS A SEREM ENTREGUES', modelo['acessorios']),
        Spacer(1, 4 * mm),
        secao('ACABAMENTO EM OBRA', modelo['obra']),
        KeepTogether([
            Spacer(1, 9 * mm),
            paragrafo(modelo['confirmacao'], texto_centro),
            Spacer(1, 17 * mm),
            Table([[paragrafo(f"Cliente: {orcamento.get('cliente_nome', '')}", texto_assinatura), '', Paragraph(f"{escape(modelo['empresa'])}<br/>{escape(modelo['cnpj'])}", texto_assinatura)]], colWidths=[(largura_tabela - 24) / 2, 24, (largura_tabela - 24) / 2], hAlign='LEFT', style=TableStyle([
                ('LINEABOVE', (0, 0), (0, 0), 0.7, azul_escuro),
                ('LINEABOVE', (2, 0), (2, 0), 0.7, azul_escuro),
                ('TOPPADDING', (0, 0), (-1, -1), 5),
            ])),
        ]),
    ])

    documento = SimpleDocTemplate(
        caminho,
        pagesize=A4,
        leftMargin=margem - 6,
        rightMargin=margem - 6,
        topMargin=altura_pagina - (altura_pagina - 28 - 59) + 12,
        bottomMargin=32,
        title=f"{orcamento.get('cliente_nome') or 'Cliente'} - {numero_orcamento_exibicao(orcamento)}",
        author='Catalão Mármores e Granitos Ltda',
    )
    documento.build(story, onFirstPage=desenhar_cabecalho, onLaterPages=desenhar_cabecalho)
    return caminho

ICONES = {
    '/inicio': '<path d="M3 11l9-8 9 8"/><path d="M5 10v10h14V10"/><path d="M10 20v-6h4v6"/>',
    '/orcamentos': '<path d="M6 3h9l4 4v14H6z"/><path d="M14 3v5h5"/><path d="M9 13h6M9 17h6"/>',
    '/clientes': '<circle cx="9" cy="8" r="3.5"/><path d="M2.5 20c0-3.5 3-6 6.5-6s6.5 2.5 6.5 6"/><path d="M16 5a3.5 3.5 0 010 7M18 14c2.200.6 3.500 2.500 3.500 5"/>',
    '/historico': '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>',
    '/materiais': '<path d="M12 3l9 5-9 5-9-5z"/><path d="M3 13l9 5 9-5"/>',
    '/financeiro': '<circle cx="12" cy="12" r="9"/><path d="M14.500 9.500c-.5-1-1.500-1.500-2.500-1.500-1.500 0-2.500.8-2.500 2s1 1.700 2.500 2 2.500.8 2.500 2-1 2-2.500 2c-1 0-2-.5-2.500-1.500M12 6v2M12 16v2"/>',
    '/funcionarios': '<circle cx="12" cy="8" r="4"/><path d="M4 21c0-4 3.500-7 8-7s8 3 8 7"/>',
    '/gerencial': '<path d="M4 20h4L19 9l-4-4L4 16z"/><path d="M13.500 6.500l4 4"/>',
}

ICONES['/plano'] = ICONE_PLANO

def icone_svg(rota):
    return f'<svg viewBox="0 0 24 24" aria-hidden="true">{ICONES.get(rota, "")}</svg>'

def pagina_base(aba_ativa, conteudo, usuario=None):
    itens_menu = [('/inicio', 'Início')] + [
        (rota, titulo) for rota, titulo in ABAS.items()
        if pode_acessar(usuario, rota) and (rota != '/funcionarios' or usuario.get('administrador'))
    ]
    menu = "".join(
        f'<a href="{rota}" class="aba {"ativa" if aba_ativa == rota else ""}">{icone_svg(rota)}<span>{titulo}</span></a>'
        for rota, titulo in itens_menu
    )
    sessao_usuario = ''
    if usuario:
        sessao_usuario = f'<span>{escape(usuario["nome"])}</span><form method="POST" action="/sair"><button class="sair" type="submit">Sair</button></form>'
    return f"""<!DOCTYPE html>
    <html lang="pt-BR">
    <head>
        <meta charset="utf-8" />
        <title>Catalão Mármores e Granitos</title>
        <link rel="preconnect" href="https://fonts.googleapis.com" />
        <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin />
        <link href="https://fonts.googleapis.com/css2?family=JetBrains+Mono:wght@400;500;600&family=Plus+Jakarta+Sans:wght@400;500;600;700&display=swap" rel="stylesheet" />
        <style>
            :root {{ color-scheme: light; --ink: #202b29; --muted: #71807c; --line: #e1e8e4; --canvas: #f4f6f5; --paper: #fff; --green: #276b58; --green-dark: #1d5143; --green-soft: #e8f2ed; --amber: #b77936; --shadow-soft: 0 8px 24px #1d342811; --font-sans: 'Plus Jakarta Sans', -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif; --font-mono: 'JetBrains Mono', ui-monospace, SFMono-Regular, Menlo, monospace; }}
            * {{ box-sizing: border-box; }}
            body {{ font-family: var(--font-sans); margin: 0; min-height: 100vh; background: var(--canvas); color: var(--ink); -webkit-font-smoothing: antialiased; text-rendering: optimizeLegibility; }}
            button, input, select, textarea {{ font-family: var(--font-sans); }}
            input[type="number"], .total-orcamento strong, .item-resumo-barra strong, .barra-fixa-info, .complemento-subtotal, .acabamento-subtotal, .kpi strong, .margem-valor, .tag-margem {{ font-variant-numeric: tabular-nums; }}
            .app {{ min-height: 100vh; }}
            .sidebar {{ position: fixed; inset: 0 auto 0 0; z-index: 2; display: flex; flex-direction: column; width: 248px; padding: 26px 16px 18px; background: linear-gradient(155deg, #243a33, #1d302a 72%); color: #f6faf7; box-shadow: 8px 0 30px #15251e12; }}
            .marca {{ display: flex; align-items: center; gap: 12px; padding: 0 10px 28px; color: inherit; text-decoration: none; }}
            .marca-simbolo {{ display: grid; place-items: center; width: 42px; height: 42px; border: 1px solid #6b8c7f88; border-radius: 12px; background: #ffffff0a; color: #dce9e2; font-size: 13px; font-weight: 750; letter-spacing: 0; }}
            .marca-texto {{ display: grid; gap: 3px; }}
            .marca-texto strong {{ font-size: 14px; font-weight: 700; }}
            .marca-texto span {{ color: #a9beb4; font-size: 11px; }}
            .nav-titulo {{ padding: 0 11px 10px; color: #91a99d; font-size: 10px; font-weight: 700; letter-spacing: 1px; }}
            .menu-abas {{ display: grid; gap: 6px; }}
            .aba {{ display: flex; align-items: center; gap: 12px; min-height: 46px; padding: 0 14px; border-radius: 10px; color: #d5e1da; text-decoration: none; font-size: 13.5px; font-weight: 600; transition: background .15s ease, color .15s ease, transform .15s ease; }}
            .aba svg {{ width: 20px; height: 20px; flex: none; fill: none; stroke: currentColor; stroke-width: 1.8; stroke-linecap: round; stroke-linejoin: round; }}
            .aba:hover {{ background: #2c473d; color: #fff; transform: translateX(3px); }}
            .aba.ativa {{ background: #f1f6f3; color: var(--green-dark); box-shadow: inset 3px 0 0 #d2ab66, 0 3px 10px #10201918; }}
            .sidebar-rodape {{ margin-top: auto; padding: 16px 10px 0; border-top: 1px solid #ffffff20; color: #a9beb4; font-size: 11px; line-height: 1.55; }}
            .sidebar-rodape span {{ display: block; margin-bottom: 5px; color: #dce9e2; font-weight: 700; }}
            .assinatura-marmorify {{ display: grid; gap: 1px; margin-top: 16px; opacity: .72; }}
            .assinatura-marmorify strong {{ color: #e4ece7; font-size: 11px; font-weight: 600; letter-spacing: .2px; }}
            .assinatura-marmorify small {{ color: #a9beb4; font-size: 9px; font-weight: 400; }}
            .principal {{ min-height: 100vh; margin-left: 248px; }}
            .topo {{ position: sticky; top: 0; z-index: 1; display: flex; align-items: center; justify-content: space-between; min-height: 78px; padding: 14px 34px; border-bottom: 1px solid #dfe6e2cc; background: #ffffffed; backdrop-filter: blur(16px); }}
            .topo-titulo {{ display: grid; gap: 4px; }}
            .logo-topo {{ display: block; width: 220px; height: 65px; object-fit: contain; object-position: left center; mix-blend-mode: multiply; }}
            .logo-login {{ display: block; width: min(100%, 320px); height: auto; margin: 0 auto 16px; object-fit: contain; mix-blend-mode: multiply; }}
            .login-panel {{ max-width: 480px; margin: 0 auto; }}
            .topo-titulo span {{ color: var(--muted); font-size: 10px; font-weight: 700; letter-spacing: 1px; }}
            .topo-titulo strong {{ font-size: 15px; font-weight: 650; }}
            .topo-meta {{ display: flex; align-items: center; gap: 18px; color: var(--muted); font-size: 12px; }}
            .topo-meta form {{ display: inline; }}
            .topo-meta .sair {{ width: auto; min-height: 30px; padding: 5px 10px; border: 1px solid var(--line); background: #fff; color: var(--ink); font-size: 12px; }}
            .indicador {{ display: flex; align-items: center; gap: 7px; color: #47735d; font-weight: 600; }}
            .indicador::before {{ width: 7px; height: 7px; border-radius: 50%; background: #54a477; content: ''; }}
            .conteudo {{ max-width: 1500px; margin: 0 auto; padding: 32px 34px 48px; }}
            h1, h2, h3, h4 {{ margin-top: 0; color: var(--ink); }}
            h2 {{ margin-bottom: 22px; font-size: 24px; font-weight: 650; }}
            h3 {{ margin-bottom: 16px; font-size: 15px; font-weight: 650; }}
            .cards {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(180px, 1fr)); gap: 14px; margin: 20px 0 24px; }}
            .card {{ min-width: 0; padding: 18px; border: 1px solid #e4eae7; border-top: 2px solid var(--green); border-radius: 12px; background: var(--paper); box-shadow: 0 3px 12px #1d342808; }}
            .card strong {{ display: block; margin-top: 10px; color: var(--green-dark); font-size: 22px; font-weight: 700; }}
            .grid {{ display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 18px; }}
            .panel {{ min-width: 0; overflow-x: auto; padding: 20px; border: 1px solid #e5ebe8; border-radius: 12px; background: var(--paper); box-shadow: 0 3px 14px #1d342808; }}
            .busca-cadastro {{ display: grid; grid-template-columns: minmax(0, 480px); align-items: end; gap: 10px; margin: 0 0 16px; }}
            .busca-cadastro [data-resultado-filtro] {{ grid-column: 1 / -1; }}
            .busca-cadastro button {{ width: auto; min-width: 110px; }}
            .ordem-historico {{ display: flex; flex-wrap: wrap; align-items: center; gap: 10px; margin-bottom: 16px; }}
            .ordem-historico label {{ margin: 0; }}
            .ordem-historico select, .ordem-historico button {{ width: auto; max-width: 100%; }}
            .auditoria {{ margin-top: 18px; }}
            .auditoria > summary {{ color: var(--ink); cursor: pointer; font-size: 15px; font-weight: 650; list-style-position: inside; }}
            .auditoria[open] > summary {{ margin-bottom: 10px; }}
            form {{ display: grid; gap: 12px; }}
            .linha {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(180px, 1fr)); gap: 12px; }}
            label {{ display: block; margin-bottom: 6px; color: #455550; font-size: 12px; font-weight: 650; }}
            input, select, textarea, button {{ width: 100%; padding: 10px 12px; border: 1px solid #d8e0dc; border-radius: 8px; background: #fff; color: var(--ink); font: inherit; font-size: 14px; }}
            input, select, textarea {{ min-height: 42px; transition: border-color .16s ease, box-shadow .16s ease, background .16s ease; }}
            input:focus, select:focus, textarea:focus {{ outline: none; border-color: #6da58a; box-shadow: 0 0 0 3px #276b581c; }}
            textarea {{ min-height: 100px; resize: vertical; }}
            button {{ min-height: 40px; border: 0; border-radius: 9px; background: var(--green); color: #fff; font-weight: 650; cursor: pointer; transition: background .15s ease, transform .15s ease, box-shadow .15s ease; }}
            button:hover {{ background: var(--green-dark); box-shadow: 0 4px 12px #1d514322; }}
            button:active {{ transform: scale(.985); }}
            button:focus-visible, a:focus-visible, summary:focus-visible {{ outline: 3px solid #78ad91; outline-offset: 2px; }}
            button.secondary {{ background: #537b69; }}
            button.warning {{ background: var(--amber); }}
            table {{ width: 100%; min-width: 520px; margin-top: 10px; border-collapse: collapse; font-size: 13px; }}
            th, td {{ padding: 12px 11px; border-bottom: 1px solid #e8eeeb; text-align: left; vertical-align: top; }}
            th {{ background: #f5f7f6; color: #5d6c66; font-size: 11px; font-weight: 700; white-space: nowrap; }}
            tbody tr:hover td {{ background: #f8faf9; }}
            tr:last-child td {{ border-bottom: 0; }}
            a.link {{ color: var(--green); text-decoration: none; font-weight: 650; }}
            a.link:hover {{ text-decoration: underline; }}
            .status {{ display: inline-block; padding: 4px 9px; border-radius: 4px; font-size: 11px; font-weight: 700; white-space: nowrap; }}
            .status-em-analise {{ background: #fff1d8; color: #91601d; }}
            .status-aprovado {{ background: #e5f2e9; color: #376a49; }}
            .status-vendido {{ background: #e6eef2; color: #426577; }}
            .status-recusado {{ background: #f8e8e5; color: #9a4c40; }}
            .muted {{ color: var(--muted); }}
            @media (max-width: 900px) {{
                .sidebar {{ width: 210px; }}
                .principal {{ margin-left: 210px; }}
                .topo {{ padding-right: 24px; padding-left: 24px; }}
                .conteudo {{ padding: 26px 24px 40px; }}
                .grid {{ grid-template-columns: 1fr; }}
            }}
            @media (max-width: 640px) {{
                .sidebar {{ position: static; width: auto; padding: 14px 14px 12px; }}
                .marca {{ padding: 0 4px 14px; }}
                .nav-titulo {{ display: none; }}
                .sidebar-rodape {{ display: block; margin-top: 8px; padding: 8px 6px 0; border-top: 1px solid #ffffff20; }}
                .assinatura-marmorify {{ display: inline-grid; margin: 6px 0 0 10px; vertical-align: top; }}
                .menu-abas {{ display: flex; gap: 4px; overflow-x: auto; padding-bottom: 2px; }}
                .aba {{ min-height: 36px; padding: 0 10px; white-space: nowrap; font-size: 12px; }}
                .principal {{ margin-left: 0; }}
                .topo {{ min-height: 64px; padding: 12px 18px; }}
                .topo-meta {{ gap: 0; }}
                .indicador {{ display: none; }}
                .conteudo {{ padding: 24px 16px 36px; }}
                h2 {{ font-size: 21px; }}
                .panel {{ padding: 15px; }}
                .busca-cadastro {{ grid-template-columns: 1fr auto; }}
                .cards {{ grid-template-columns: repeat(auto-fit, minmax(145px, 1fr)); gap: 10px; }}
                .card {{ padding: 14px; }}
                .card strong {{ font-size: 19px; }}
            }}
        </style>
    </head>
    <body>
        <div class="app">
            <aside class="sidebar">
                <a class="marca" href="/inicio">
                    <span class="marca-texto"><strong>Catalão Mármores e Granitos</strong><span>Sistema de gestão</span></span>
                </a>
                <div class="nav-titulo">GESTÃO</div>
                <nav class="menu-abas" aria-label="Navegação principal">{menu}</nav>
                <div class="assinatura-marmorify"><strong>Marmorify</strong><small>by Guilherme R. Pessoa</small></div>
            </aside>
            <main class="principal">
                <header class="topo">
                    <div class="topo-titulo"><img src="/logo.png" alt="Catalão Mármores e Granitos" class="logo-topo"><strong>Gestão de operações</strong></div>
                    <div class="topo-meta"><span class="indicador">Sistema ativo</span>{sessao_usuario}<time>{datetime.now().strftime('%d/%m/%Y')}</time></div>
                </header>
                <section class="conteudo">{aviso_gravacao()}{conteudo}</section>
            </main>
        </div>
        <style>
            .action-backdrop {{ display:none; position:fixed; inset:0; z-index:90; background:#18231e88; backdrop-filter:blur(2px); }}
            .action-backdrop.visible {{ display:block; }}
            details > .acoes-menu {{ display:none !important; }}
            details[open] > .acoes-menu {{ display:block !important; position:fixed !important; z-index:91 !important; top:50% !important; left:50% !important; right:auto !important; transform:translate(-50%,-50%) !important; width:min(520px,calc(100vw - 28px)) !important; max-height:84vh !important; overflow:auto !important; padding:0 16px 16px !important; border:1px solid #d4ded9; border-radius:10px; background:#fff; box-shadow:0 24px 70px #10201955; }}
            .action-menu-head {{ position:sticky; top:0; z-index:2; display:flex; align-items:center; justify-content:space-between; gap:16px; margin:0 -16px 14px; padding:16px; border-bottom:1px solid var(--line); background:#fff; }}
            .action-menu-head strong {{ overflow-wrap:anywhere; color:var(--ink); font-size:15px; }}
            .action-menu-close {{ flex:none; width:36px; min-height:36px; padding:0; border-radius:8px; background:#edf2ef; color:var(--ink); font-size:23px; line-height:1; }}
            .action-menu-close:hover {{ background:#dfe9e3; color:var(--ink); }}
            .action-menu-head + form {{ margin-top:0; }}
        </style>
        <script>
            (() => {{
                const fundo = document.createElement('div');
                fundo.className = 'action-backdrop';
                document.body.append(fundo);
                const fecharTudo = () => {{
                    document.querySelectorAll('details[open] > .acoes-menu').forEach(menu => {{ menu.parentElement.open = false; }});
                    fundo.classList.remove('visible');
                    document.body.style.overflow = '';
                }};
                document.querySelectorAll('details > .acoes-menu').forEach(menu => {{
                    const details = menu.parentElement;
                    const linha = details.closest('tr');
                    const celulas = linha ? linha.querySelectorAll(':scope > td') : [];
                    const nomeEdicao = menu.querySelector('input[name="nome"]')?.value;
                    const nomeHistorico = linha?.querySelector('td:nth-child(6) .status') ? `${{celulas[0]?.textContent.trim()}} · ${{celulas[1]?.textContent.trim()}}` : '';
                    const nome = details.dataset.titulo || nomeEdicao || nomeHistorico || (details.closest('.grupo-cadastro') ? celulas[2]?.textContent : celulas[0]?.textContent) || '';
                    const titulo = details.querySelector(':scope > summary')?.textContent.trim() || 'Ações';
                    const cabecalho = document.createElement('div');
                    cabecalho.className = 'action-menu-head';
                    const texto = document.createElement('strong');
                    texto.textContent = titulo.startsWith('Orçamentos') ? `Orçamentos de ${{nome.trim()}}` : `${{titulo}}${{nome.trim() ? `: ${{nome.trim()}}` : ''}}`;
                    const fechar = document.createElement('button');
                    fechar.type = 'button';
                    fechar.className = 'action-menu-close';
                    fechar.title = 'Fechar';
                    fechar.setAttribute('aria-label', 'Fechar ações');
                    fechar.textContent = '×';
                    fechar.addEventListener('click', fecharTudo);
                    cabecalho.append(texto, fechar);
                    menu.prepend(cabecalho);
                    details.addEventListener('toggle', () => {{
                        if (details.open) {{
                            document.querySelectorAll('details[open] > .acoes-menu').forEach(outro => {{ if (outro !== menu) outro.parentElement.open = false; }});
                            fundo.classList.add('visible');
                            document.body.style.overflow = 'hidden';
                            fechar.focus();
                        }} else if (!document.querySelector('details[open] > .acoes-menu')) {{
                            fundo.classList.remove('visible');
                            document.body.style.overflow = '';
                        }}
                    }});
                }});
                fundo.addEventListener('click', fecharTudo);
                document.addEventListener('keydown', evento => {{ if (evento.key === 'Escape') fecharTudo(); }});
            }})();
            (() => {{
                const normalizar = texto => texto.normalize('NFD').replace(/[\\u0300-\\u036f]/g, '').toLocaleLowerCase('pt-BR');
                document.querySelectorAll('[data-filtro-local]').forEach(campo => {{
                    const alvos = [...document.querySelectorAll(campo.dataset.filtroLocal)];
                    if (!alvos.length) return;
                    let resultado = campo.parentElement.querySelector('[data-resultado-filtro]');
                    if (!resultado) {{
                        resultado = document.createElement('small');
                        resultado.className = 'muted';
                        resultado.setAttribute('data-resultado-filtro', '');
                        resultado.setAttribute('aria-live', 'polite');
                        campo.parentElement.append(resultado);
                    }}
                    const filtrar = () => {{
                        const termo = normalizar(campo.value.trim());
                        let visiveis = 0;
                        alvos.forEach(alvo => {{
                            [...alvo.querySelectorAll('tr')].forEach(linha => {{
                                if (!linha.querySelector(':scope > td') || linha.querySelector(':scope > td[colspan]')) return;
                                const texto = [...linha.cells].filter(celula => !celula.querySelector('details')).map(celula => celula.innerText).join(' ');
                                linha.hidden = termo !== '' && !normalizar(texto).includes(termo);
                                if (!linha.hidden) visiveis++;
                            }});
                        }});
                        resultado.textContent = termo && visiveis === 0 ? 'Nenhum resultado encontrado' : `${{visiveis}} resultado(s)`;
                    }};
                    campo.addEventListener('input', filtrar);
                    filtrar();
                }});
            }})();
        </script>
    </body>
    </html>
    """

def orcamentos_do_cliente_html(cliente):
    lista = [o for o in banco_orcamentos if o.get('cliente_id') == cliente['id'] and o.get('ativo', True)]
    itens = ''.join(
        f"<div><a class='link' href='/emitir_orcamento?id={escape(o['numero'])}'>{escape(o['numero'])}</a> - {moeda(o.get('valor_total', 0))} - {escape(o.get('status', 'Em análise'))}</div>"
        for o in sorted(lista, key=lambda o: o.get('data', ''), reverse=True)
    ) or "<div class='muted'>Nenhum orçamento.</div>"
    return f"<details data-titulo='{escape(cliente['nome'])}'><summary>Orçamentos ({len(lista)})</summary><div class='acoes-menu'>{itens}<p><a class='link' href='/orcamentos?cliente={escape(cliente['id'])}'>+ Novo orçamento</a></p></div></details>"

def renderizar_clientes(usuario=None, busca=''):
    linhas = "".join(
        f"<tr><td>{escape(cliente['nome'])}</td><td>{escape(cliente.get('telefone', '-'))}</td><td>{escape(cliente.get('endereco', cliente.get('cidade', '-')))}</td><td>{escape(cliente.get('observacoes', '-'))}</td><td>{orcamentos_do_cliente_html(cliente)}</td><td><details><summary>Ações</summary><div class='acoes-menu'><form method='POST' action='/alterar_cliente'><input type='hidden' name='id' value='{escape(cliente['id'])}'><label>Nome</label><input name='nome' value='{escape(cliente['nome'])}' required><label>Telefone</label><input name='telefone' value='{escape(cliente.get('telefone', ''))}'><label>Endereço</label><input name='endereco' value='{escape(cliente.get('endereco', cliente.get('cidade', '')))}'><label>Observações</label><input name='observacoes' value='{escape(cliente.get('observacoes', ''))}'><button type='submit'>Salvar alterações</button></form><form method='POST' action='/excluir_cliente' onsubmit='return confirm(\"Excluir este cliente?\")'><input type='hidden' name='id' value='{escape(cliente['id'])}'><button class='warning' type='submit'>Excluir cliente</button></form></div></details></td></tr>"
        for cliente in banco_clientes if cliente.get('ativo', True) and busca.casefold() in cliente.get('nome', '').casefold()
    ) or '<tr><td colspan="6" class="muted">Nenhum cliente cadastrado.</td></tr>'

    if not pode_acessar(usuario, '/clientes', escrever=True):
        linhas_leitura = ''.join(
            f"<tr><td>{escape(cliente.get('nome', ''))}</td><td>{escape(cliente.get('telefone', '-'))}</td><td>{escape(cliente.get('endereco', cliente.get('cidade', '-')))}</td><td>{escape(cliente.get('observacoes', '-'))}</td></tr>"
            for cliente in banco_clientes if cliente.get('ativo', True) and busca.casefold() in cliente.get('nome', '').casefold()
        ) or '<tr><td colspan="4" class="muted">Nenhum cliente cadastrado.</td></tr>'
        return pagina_base('/clientes', f"<h2>Clientes</h2><div class='busca-cadastro'><input type='search' data-filtro-local='#lista-clientes' value='{escape(busca)}' placeholder='Buscar por nome, telefone ou endereço'></div><div class='panel'><table id='lista-clientes'><tr><th>Nome</th><th>Telefone</th><th>Endereço</th><th>Observações</th></tr>{linhas_leitura}</table></div>", usuario)

    return pagina_base(
        "/clientes",
        f"""
        <style>.acoes-menu {{ position:absolute; z-index:3; right:0; min-width:260px; padding:12px; border:1px solid #d4ded9; border-radius:6px; background:#fff; box-shadow:0 8px 24px #18231e22; }} details {{ position:relative; }} .acoes-menu form {{ margin-bottom:10px; }} .acoes-menu form:last-child {{ margin-bottom:0; }}</style>
        <h2>Cadastro de clientes</h2>
        <div class="busca-cadastro"><input type="search" data-filtro-local="#lista-clientes" value="{escape(busca)}" placeholder="Buscar por nome, telefone ou endereço"></div>
        <div class="grid">
            <div class="panel">
                <form method="POST" action="/salvar_cliente">
                    <div class="linha">
                        <div><label>Nome</label><input type="text" name="nome" required></div>
                        <div><label>Telefone</label><input type="text" name="telefone"></div>
                    </div>
                    <div class="linha">
                        <div><label>Endereço</label><input type="text" name="endereco"></div>
                        <div><label>Observações</label><input type="text" name="observacoes"></div>
                    </div>
                    <button type="submit">Salvar cliente</button>
                </form>
            </div>
            <div class="panel">
                <h3>Lista de clientes</h3>
                <table id="lista-clientes">
                    <tr><th>Nome</th><th>Telefone</th><th>Endereço</th><th>Observações</th><th>Orçamentos</th><th>Ações</th></tr>
                    {linhas}
                </table>
            </div>
        </div>
        """,
        usuario,
    )

def renderizar_materiais(usuario=None, busca=''):
    def opcoes_base(selecionado='', incluir_peca=False):
        opcoes = []
        if incluir_peca:
            opcoes.append(f"<option class='opt-peca' value='__peca__' {'selected' if selecionado == '__peca__' else ''}>Mesmo m² da pedra da peça (automático)</option>")
            opcoes.append(f"<option value='' {'selected' if selecionado == '' else ''}>Preço próprio fixo abaixo</option>")
        else:
            opcoes.append("<option value=''>Selecione o material...</option>")
        opcoes.extend(
            f"<option value='{escape(m['id'])}' {'selected' if m['id'] == selecionado else ''}>{escape(m['nome'])} - {moeda(m['preco_unitario'])}/m²</option>"
            for m in banco_materiais if m.get('ativo', True) and m.get('tipo', 'material') == 'material'
        )
        return ''.join(opcoes)

    ativos = [
        item for item in banco_materiais
        if item.get('ativo', True) and busca.casefold() in item.get('nome', '').casefold()
    ]
    linhas = {'material': [], 'adicional': [], 'acabamento': [], 'servico': []}
    for material in ativos:
        unidade_atual = material.get('unidade', 'm²')
        tipo_atual = material.get('tipo', 'material')
        opcoes_unidade = ''.join(
            f"<option value='{unidade}' {'selected' if unidade_atual == unidade else ''}>{rotulo}</option>"
            for unidade, rotulo in [('m²', 'm²'), ('metro linear', 'Metro linear'), ('unidade', 'Unidade'), ('m² + linear', 'm² + metro linear')]
        )
        opcoes_tipo = ''.join(
            f"<option value='{tipo}' {'selected' if tipo_atual == tipo else ''}>{rotulo}</option>"
            for tipo, rotulo in [('material', 'Material'), ('adicional', 'Adicional da peça'), ('acabamento', 'Acabamento'), ('servico', 'Serviço')]
        )
        tipo_texto = {'adicional': 'Adicional', 'acabamento': 'Acabamento', 'servico': 'Serviço'}.get(tipo_atual, 'Material')
        tipo_key = tipo_atual if tipo_atual in linhas else 'material'
        linhas[tipo_key].append(f"""
            <tr><td>{tipo_texto}</td><td>{escape(material.get('codigo', ''))}</td><td>{escape(material.get('nome', ''))}</td>
            <td>{escape(material.get('categoria', ''))}</td><td>{escape(unidade_atual)}</td><td>{preco_material_exibicao(material)}</td>
            <td><details><summary>Ações</summary><div class='acoes-menu'>
                <form method='POST' action='/alterar_material' class='form-editar-material'>
                    <input type='hidden' name='id' value='{escape(material['id'])}'>
                    <label>Tipo</label><select name='tipo'>{opcoes_tipo}</select>
                    <label>Código</label><input name='codigo' value='{escape(material.get('codigo', ''))}' required>
                    <label>Nome</label><input name='nome' value='{escape(material.get('nome', ''))}' required>
                    <label>Categoria</label><input name='categoria' value='{escape(material.get('categoria', ''))}' required>
                    <div class='edit-unidade-wrap'><label>Unidade</label><select name='unidade'>{opcoes_unidade}</select></div>
                    <div class='edit-base-wrap' hidden>
                        <label>Material base (usa o valor do m² dele)</label>
                        <select name='material_base_id'>{opcoes_base(material.get('material_base_id', ''), incluir_peca=True)}</select>
                    </div>
                    <div class='so-simples'><label class='edit-preco-label'>Preço por m²/unidade principal</label><input type='number' min='0' step='0.01' name='preco_unitario' value='{float(material.get('preco_unitario', 0)):.2f}'></div>
                    <div class='so-combinado' hidden>
                        <label>Largura da faixa (m) - ex.: 0,10</label><input type='number' min='0' step='0.01' name='largura_m' value='{float(material.get('largura_m', 0)):.2f}'>
                        <label>Preço por metro linear</label><input type='number' min='0' step='0.01' name='preco_linear' value='{float(material.get('preco_linear', 0)):.2f}'>
                    </div>
                    <div class='edit-aux-wrap'><label><input type='checkbox' name='permite_auxiliar' value='1' style='width:auto' {'checked' if material.get('permite_auxiliar') else ''}> Permite acabamento auxiliar no orçamento</label></div>
                    <button type='submit'>Salvar alterações</button>
                </form>
                <form method='POST' action='/excluir_material' onsubmit='return confirm(\"Excluir este cadastro?\")'>
                    <input type='hidden' name='id' value='{escape(material['id'])}'><button class='warning' type='submit'>Excluir</button>
                </form>
            </div></details></td></tr>
        """)
    def tabela_tipo(chave, titulo, detalhe):
        linhas_tipo = ''.join(linhas[chave]) or '<tr><td colspan="7" class="muted">Nenhum cadastro neste grupo.</td></tr>'
        return f"<section class='grupo-cadastro grupo-{chave}'><header><span>{titulo}</span><small>{detalhe}</small></header><table><tr><th>Tipo</th><th>Código</th><th>Nome</th><th>Categoria</th><th>Unidade</th><th>Preço</th><th>Ações</th></tr>{linhas_tipo}</table></section>"

    if not pode_acessar(usuario, '/materiais', escrever=True):
        linhas_leitura = ''.join(
            f"<tr><td>{escape(item.get('codigo', ''))}</td><td>{escape(item.get('nome', ''))}</td><td>{escape(item.get('categoria', ''))}</td><td>{escape(item.get('unidade', 'm²'))}</td><td>{preco_material_exibicao(item)}</td></tr>"
            for item in ativos
        ) or '<tr><td colspan="5" class="muted">Nenhum material cadastrado.</td></tr>'
        return pagina_base('/materiais', f"<h2>Materiais</h2><div class='busca-cadastro'><input type='search' data-filtro-local='#lista-materiais' value='{escape(busca)}' placeholder='Buscar por código, nome ou categoria'></div><div class='panel'><table id='lista-materiais'><tr><th>Código</th><th>Nome</th><th>Categoria</th><th>Unidade</th><th>Preço</th></tr>{linhas_leitura}</table></div>", usuario)

    opcoes_unidade_novo = ''.join(
        f"<option value='{unidade}'>{rotulo}</option>"
        for unidade, rotulo in [('m²', 'Metro quadrado (m²)'), ('metro linear', 'Metro linear (m)'), ('unidade', 'Unidade'), ('m² + linear', 'm² + metro linear')]
    )
    return pagina_base('/materiais', f"""
        <style>
            .materiais-layout {{ display:grid; grid-template-columns:minmax(320px,.85fr) minmax(500px,1.5fr); gap:18px; align-items:start; }}
            .cadastro-form {{ padding:20px; border-top:4px solid var(--green); }}
            .cadastro-form h3 {{ margin:0 0 16px; }}
            .grupo-cadastro {{ margin-bottom:16px; overflow:hidden; border:1px solid var(--line); border-radius:8px; background:#fff; }}
            .grupo-cadastro header {{ display:flex; justify-content:space-between; align-items:center; gap:12px; padding:12px 14px; background:#edf3ef; border-bottom:1px solid var(--line); }}
            .grupo-cadastro header span {{ font-weight:700; }} .grupo-cadastro header small {{ color:var(--muted); }}
            .grupo-adicional header {{ background:#e9f4ee; }}
            .grupo-acabamento header {{ background:#fff3e2; }} .grupo-servico header {{ background:#eaf2f8; }}
            .grupo-cadastro table {{ margin:0; }}
            .tipo-cadastro {{ display:grid; grid-template-columns:repeat(2,1fr); gap:6px; margin:8px 0 16px; padding:5px; border:1px solid var(--line); border-radius:8px; background:#f3f6f4; }}
            .tipo-cadastro label {{ display:flex; align-items:center; justify-content:center; gap:5px; margin:0; padding:9px 6px; border-radius:6px; text-align:center; cursor:pointer; font-weight:700; font-size:12.5px; }}
            .tipo-cadastro input {{ width:auto; margin:0; min-height:auto; }}
            .campos-tipo {{ padding:14px; margin:12px 0; border-radius:7px; background:#f7f9f8; border-left:4px solid var(--green); display:grid; gap:10px; }}
            .campos-tipo[hidden], [hidden] {{ display:none !important; }}
            .campos-adicional {{ border-left-color:#2f8f6b; background:#f1f9f5; }}
            .campos-acabamento {{ border-left-color:var(--amber); background:#fff9ef; }} .campos-servico {{ border-left-color:#3b7ea1; background:#f1f7fb; }}
            .acoes-menu {{ position:absolute; z-index:3; right:0; min-width:280px; max-height:70vh; overflow:auto; padding:12px; border:1px solid #d4ded9; border-radius:6px; background:#fff; box-shadow:0 8px 24px #18231e22; }} .grupo-cadastro .acoes-menu {{ position:fixed; z-index:50; top:12vh; right:20px; width:min(420px, calc(100vw - 32px)); max-height:76vh; }} details {{ position:relative; }} .acoes-menu form {{ margin-bottom:10px; }} .acoes-menu form:last-child {{ margin-bottom:0; }}
            @media(max-width:1000px) {{ .materiais-layout {{ grid-template-columns:1fr; }} }}
        </style>
        <h2>Cadastro de materiais e acabamentos</h2>
        <div class='busca-cadastro'><input type='search' data-filtro-local='.grupo-cadastro table' value='{escape(busca)}' placeholder='Buscar por código, nome ou categoria'></div>
        <div class='materiais-layout'><div class='panel cadastro-form'><h3>Novo cadastro</h3><form method='POST' action='/salvar_material' id='form-novo-material'>
            <label>Tipo de cadastro</label>
            <div class='tipo-cadastro'>
                <label><input type='radio' name='tipo' value='material' checked>Material</label>
                <label><input type='radio' name='tipo' value='adicional'>Adicional da peça</label>
                <label><input type='radio' name='tipo' value='acabamento'>Acabamento</label>
                <label><input type='radio' name='tipo' value='servico'>Serviço</label>
            </div>
            <div class='linha'><div><label>Código</label><input name='codigo' required></div><div><label>Nome</label><input name='nome' required></div></div>
            <div><label>Categoria</label><input name='categoria' required></div>
            <div class='campos-tipo campos-material'>
                <h4>Material (Pedra / Chapa)</h4>
                <label>Unidade de cobrança</label><input value='Metro quadrado (m²)' readonly><input type='hidden' name='unidade_material' value='m²'>
                <label>Preço por m²</label><input type='number' min='0' step='0.01' name='preco_material' value='0'>
            </div>
            <div class='campos-tipo campos-adicional' hidden>
                <h4>Adicional da peça (Saia, Frontão, Cuba, Rodopia)</h4>
                <label>Unidade de cobrança</label><select name='unidade_adicional'>{opcoes_unidade_novo}</select>
                <div class='adicional-base-wrap'>
                    <label>Cobrança do m²</label>
                    <select name='material_base_adicional'>{opcoes_base('__peca__', incluir_peca=True)}</select>
                </div>
                <div class='adicional-preco-wrap' hidden>
                    <label class='adicional-preco-label'>Preço</label>
                    <input type='number' min='0' step='0.01' name='preco_adicional' value='0'>
                </div>
                <div class='adicional-combinado-wrap' hidden>
                    <label>Largura da faixa (m) - ex.: 0,05 ou 0,10</label><input type='number' min='0' step='0.01' name='largura_adicional' value='0.10'>
                    <label>Preço por metro linear</label><input type='number' min='0' step='0.01' name='preco_linear_adicional' value='0'>
                </div>
            </div>
            <div class='campos-tipo campos-acabamento' hidden>
                <h4>Acabamento</h4>
                <label>Unidade de cobrança</label><select name='unidade_acabamento'>{opcoes_unidade_novo}</select>
                <div class='so-simples'><label>Preço principal</label><input type='number' min='0' step='0.01' name='preco_unitario' value='0'></div>
                <div class='so-combinado' hidden>
                    <label>Material base (usa o valor do m² dele)</label><select name='material_base_id'>{opcoes_base()}</select>
                    <label>Largura da faixa (m) - ex.: 0,10</label><input type='number' min='0' step='0.01' name='largura_m' value='0'>
                    <div><label>Preço por metro linear</label><input type='number' min='0' step='0.01' name='preco_linear' value='0'></div>
                </div>
                <label><input type='checkbox' name='permite_auxiliar' value='1' style='width:auto;min-height:auto'> Permite acabamento auxiliar no orçamento (botão "+ Outro acabamento")</label>
            </div>
            <div class='campos-tipo campos-servico' hidden>
                <h4>Serviço</h4>
                <label>Unidade de cobrança</label><select name='unidade_servico'>{opcoes_unidade_novo}</select>
                <label>Preço do serviço</label><input type='number' min='0' step='0.01' name='preco_servico' value='0'>
            </div>
            <button type='submit'>Salvar cadastro</button>
        </form></div><div><h3>Cadastros existentes</h3>{tabela_tipo('material', 'Materiais', 'Pedras e chapas')}{tabela_tipo('adicional', 'Adicionais da peça', 'Saias, frontões, rodopias, cubas e itens extras')}{tabela_tipo('acabamento', 'Acabamentos', 'Perfis, 45° e polimentos')}{tabela_tipo('servico', 'Serviços', 'Serviços adicionais')}</div></div>
        <script>
            (() => {{
                const alternarNovo = form => {{
                    const tipo = form.querySelector('[name="tipo"]:checked')?.value || 'material';
                    form.querySelectorAll('.campos-tipo').forEach(e => e.hidden = !e.classList.contains(`campos-${{tipo}}`));

                    const unidadeAdic = form.querySelector('[name="unidade_adicional"]')?.value || 'm²';
                    const baseAdic = form.querySelector('[name="material_base_adicional"]')?.value || '';
                    const usaAreaAdic = unidadeAdic === 'm²' || unidadeAdic === 'm² + linear';
                    const combAdic = unidadeAdic === 'm² + linear';
                    const baseWrapAdic = form.querySelector('.adicional-base-wrap');
                    const precoWrapAdic = form.querySelector('.adicional-preco-wrap');
                    const combWrapAdic = form.querySelector('.adicional-combinado-wrap');
                    if (baseWrapAdic) baseWrapAdic.hidden = !usaAreaAdic;
                    if (combWrapAdic) combWrapAdic.hidden = !combAdic;
                    if (precoWrapAdic) {{
                        precoWrapAdic.hidden = usaAreaAdic && baseAdic !== '';
                        precoWrapAdic.querySelector('.adicional-preco-label').textContent =
                            unidadeAdic === 'unidade' ? 'Preço por unidade (R$)' :
                            unidadeAdic === 'metro linear' ? 'Preço por metro linear (R$)' : 'Preço fixo por m² (R$)';
                    }}

                    const unidadeAcab = form.querySelector('[name="unidade_acabamento"]')?.value || 'm²';
                    const combAcab = tipo === 'acabamento' && unidadeAcab === 'm² + linear';
                    form.querySelectorAll('.campos-acabamento .so-combinado').forEach(e => e.hidden = !combAcab);
                    form.querySelectorAll('.campos-acabamento .so-simples').forEach(e => e.hidden = combAcab);

                    form.querySelectorAll('input, select').forEach(el => {{
                        if (el.name === 'tipo' || el.name === 'codigo' || el.name === 'nome' || el.name === 'categoria') return;
                        el.disabled = el.closest('[hidden]') !== null;
                    }});
                }};

                const alternarEdicao = form => {{
                    const tipo = form.querySelector('[name="tipo"]')?.value || 'material';
                    const unidadeWrap = form.querySelector('.edit-unidade-wrap');
                    const unidadeSel = form.querySelector('[name="unidade"]');
                    if (tipo === 'material' && unidadeSel) unidadeSel.value = 'm²';
                    if (unidadeWrap) unidadeWrap.hidden = tipo === 'material';
                    const unidade = unidadeSel?.value || 'm²';

                    const baseWrap = form.querySelector('.edit-base-wrap');
                    const baseSel = form.querySelector('[name="material_base_id"]');
                    if (baseSel) {{
                        const optPeca = baseSel.querySelector('.opt-peca');
                        if (optPeca) optPeca.hidden = tipo !== 'adicional';
                        if (tipo !== 'adicional' && baseSel.value === '__peca__') baseSel.value = '';
                    }}
                    const baseVal = baseSel?.value || '';
                    const simplesWrap = form.querySelector('.so-simples');
                    const combWrap = form.querySelector('.so-combinado');
                    const auxWrap = form.querySelector('.edit-aux-wrap');

                    if (tipo === 'adicional') {{
                        const usaArea = unidade === 'm²' || unidade === 'm² + linear';
                        const comb = unidade === 'm² + linear';
                        if (baseWrap) baseWrap.hidden = !usaArea;
                        if (combWrap) combWrap.hidden = !comb;
                        if (simplesWrap) {{
                            simplesWrap.hidden = usaArea && baseVal !== '';
                            simplesWrap.querySelector('.edit-preco-label').textContent =
                                unidade === 'unidade' ? 'Preço por unidade (R$)' :
                                unidade === 'metro linear' ? 'Preço por metro linear (R$)' : 'Preço fixo por m² (R$)';
                        }}
                        if (auxWrap) auxWrap.hidden = true;
                    }} else if (tipo === 'acabamento') {{
                        const comb = unidade === 'm² + linear';
                        if (baseWrap) baseWrap.hidden = !comb;
                        if (combWrap) combWrap.hidden = !comb;
                        if (simplesWrap) {{
                            simplesWrap.hidden = comb;
                            simplesWrap.querySelector('.edit-preco-label').textContent = 'Preço por m²/unidade principal';
                        }}
                        if (auxWrap) auxWrap.hidden = false;
                    }} else {{
                        if (baseWrap) baseWrap.hidden = true;
                        if (combWrap) combWrap.hidden = true;
                        if (simplesWrap) {{
                            simplesWrap.hidden = false;
                            simplesWrap.querySelector('.edit-preco-label').textContent = 'Preço por m²/unidade principal';
                        }}
                        if (auxWrap) auxWrap.hidden = tipo !== 'servico' && tipo !== 'acabamento';
                    }}

                    form.querySelectorAll('input, select').forEach(el => {{
                        if (el.type === 'hidden' || el.name === 'tipo' || el.name === 'codigo' || el.name === 'nome' || el.name === 'categoria') return;
                        el.disabled = el.closest('[hidden]') !== null;
                    }});
                }};

                const formNovo = document.getElementById('form-novo-material');
                if (formNovo) {{
                    formNovo.addEventListener('change', () => alternarNovo(formNovo));
                    alternarNovo(formNovo);
                }}
                document.querySelectorAll('.form-editar-material').forEach(form => {{
                    form.addEventListener('change', () => alternarEdicao(form));
                    alternarEdicao(form);
                }});
            }})();
        </script>
    """, usuario)
def renderizar_historico(usuario=None, ordem='recentes'):
    linhas = []
    ordem = 'antigos' if ordem == 'antigos' else 'recentes'
    orcamentos_ordenados = [item for _, item in sorted(enumerate(banco_orcamentos), key=lambda par: (par[1].get('data', ''), par[0]), reverse=ordem == 'recentes') if item.get('ativo', True)]
    filtro_ordem = f"<form method='GET' action='/historico' class='ordem-historico'><label for='ordem-historico'>Ordenar por data</label><select id='ordem-historico' name='ordem' onchange='this.form.submit()'><option value='recentes' {'selected' if ordem == 'recentes' else ''}>Mais recentes primeiro</option><option value='antigos' {'selected' if ordem == 'antigos' else ''}>Mais antigos primeiro</option></select><noscript><button type='submit'>Aplicar</button></noscript></form>"
    formas_recebimento_opcoes = ''.join(
        f"<option value='{escape(forma['id'])}'>{escape(forma['nome'])}</option>"
        for forma in banco_formas_pagamento if forma.get('ativo', True)
    ) or '<option value="">Cadastre uma forma de pagamento</option>'
    for orcamento in orcamentos_ordenados:
        if not orcamento.get('ativo', True):
            continue
        numero = escape(orcamento['numero'])
        status = orcamento.get('status', 'Em análise')
        status_exibicao = 'Aprovado / Em produção' if status == 'Em produção' else status
        revisao = f".R{int(orcamento.get('revisao', 0))}" if orcamento.get('revisao', 0) else ''
        revisado_por = f"<br><small>Revisado por {escape(orcamento.get('revisado_por', ''))} em {escape(orcamento.get('revisado_em', ''))}</small>" if orcamento.get('revisao', 0) else ''
        parcelas = orcamento.get('parcelas_previstas', [])
        entrada = parcelas[0] if parcelas else {}
        entrada_valor_atual = float(orcamento.get('entrada_valor', entrada.get('valor', 0)))
        saldo_recebimento = max(0, round(float(orcamento.get('valor_total', 0)) - recebido_orcamento(orcamento['numero']), 2))
        registro_recebimento = ''
        pode_registrar_recebimento = pode_acessar(usuario, '/financeiro', escrever=True)
        status_recebivel = status in ('Aprovado', 'Em produção', 'Concluído', 'Vendido')
        if pode_registrar_recebimento and status_recebivel and saldo_recebimento > 0:
            registro_recebimento = f"""
                <form method='POST' action='/registrar_recebimento' class='recebimento-historico'>
                    <input type='hidden' name='orcamento_numero' value='{numero}'>
                    <strong>Registrar recebimento</strong>
                    <small>Saldo atual: {moeda(saldo_recebimento)}</small>
                    <label>Valor recebido</label><input type='number' name='valor' min='0.01' max='{saldo_recebimento:.2f}' step='0.01' value='{saldo_recebimento:.2f}' required>
                    <label>Etapa</label><select name='etapa'><option>Entrada</option><option>Entrega do material</option><option>Pagamento parcial</option><option>Outro</option></select>
                    <label>Forma de pagamento</label><select name='forma_pagamento_id' required>{formas_recebimento_opcoes}</select>
                    <label>Data</label><input type='date' name='data' value='{datetime.now().date().isoformat()}' required>
                    <button type='submit'>Confirmar recebimento</button>
                </form>
            """
        acoes_status = ''
        if status == 'Em análise':
            acoes_status = f"<form method='POST' action='/aprovar_orcamento'><input type='hidden' name='numero' value='{numero}'><button class='secondary' type='submit'>Aprovar e iniciar produção</button></form>"
        elif status == 'Em produção':
            acoes_status = f"<form method='POST' action='/concluir_orcamento'><input type='hidden' name='numero' value='{numero}'><button type='submit'>Marcar como concluído</button></form>"
        gordura_pct = float(orcamento.get('gordura_percentual', 0) or 0)
        subtotal_base_hist = float(orcamento.get('subtotal_itens', 0) or 0)
        subtotal_gord_hist = float(orcamento.get('subtotal_com_gordura', 0) or 0)
        if subtotal_gord_hist > 0 and subtotal_base_hist > 0:
            valor_gordura_hist = max(0.0, round(subtotal_gord_hist - subtotal_base_hist, 2))
        elif gordura_pct > 0:
            total_bruto_hist = float(orcamento.get('valor_total', 0) or 0) + float(orcamento.get('desconto_valor', 0) or 0)
            valor_gordura_hist = max(0.0, round(total_bruto_hist - (total_bruto_hist / (1 + gordura_pct / 100)), 2))
        else:
            valor_gordura_hist = 0.0
        gordura_txt = f"{gordura_pct:g}%".replace('.', ',')
        classe_margem = 'tag-margem alta' if gordura_pct > 100 else ('tag-margem' if gordura_pct > 0 else 'tag-margem zero')
        detalhe_margem = f"<br><small class='margem-valor'>+{moeda(valor_gordura_hist)}</small>" if gordura_pct > 0 and valor_gordura_hist > 0 else ''
        celula_margem = f"<span class='{classe_margem}'>{gordura_txt}</span>{detalhe_margem}"
        linhas.append(f"""
            <tr><td>{escape(orcamento['cliente_nome'])}</td><td>{numero}{revisao}</td><td>{escape(orcamento.get('material_nome', '-'))}</td>
            <td>{len(orcamento.get('itens', [])) or 1}</td><td>{moeda(orcamento['valor_total'])}</td>
            <td>{celula_margem}</td>
            <td><span class='status'>{escape(status_exibicao)}</span>{revisado_por}</td>
            <td><a class='link' href='/emitir_orcamento?id={numero}' target='_blank'>PDF</a></td>
            <td><details><summary>Ações</summary><div class='acoes-menu'>
                <form method='POST' action='/alterar_orcamento'>
                    <input type='hidden' name='numero' value='{numero}'>
                    <label>Observações</label><textarea name='observacoes'>{escape(orcamento.get('observacoes', ''))}</textarea>
                    <label>Entrada (R$)</label><input type='number' name='entrada_valor' min='0' max='{float(orcamento.get('valor_total', 0)):.2f}' step='0.01' value='{entrada_valor_atual:.2f}'>
                    <label>Prazo de entrega (dias)</label><input type='number' name='prazo_entrega_dias' min='1' step='1' value='{int(orcamento.get('prazo_entrega_dias', 6))}'>
                    <a class='link' href='/orcamentos?editar={numero}'>Revisar orçamento e itens</a>
                </form>
                {registro_recebimento}
                {acoes_status}
                <form method='POST' action='/excluir_orcamento' onsubmit='return confirm(\"Arquivar este orçamento?\")'>
                    <input type='hidden' name='numero' value='{numero}'><button class='warning' type='submit'>Excluir orçamento</button>
                </form>
            </div></details></td></tr>
        """)
    linhas = ''.join(linhas) or '<tr><td colspan="9" class="muted">Nenhum orçamento registrado.</td></tr>'

    if not pode_acessar(usuario, '/historico', escrever=True):
        def _celula_margem_leitura(it):
            gp = float(it.get('gordura_percentual', 0) or 0)
            sb = float(it.get('subtotal_itens', 0) or 0)
            sg = float(it.get('subtotal_com_gordura', 0) or 0)
            vg = max(0.0, round(sg - sb, 2)) if (sg > 0 and sb > 0) else 0.0
            gt = f"{gp:g}%".replace('.', ',')
            det = f"<br><small style='color:#53645c;'>+{moeda(vg)}</small>" if (gp > 0 and vg > 0) else ''
            return f"<strong>{gt}</strong>{det}" if gp > 0 else gt
        linhas_leitura = ''.join(
            f"<tr><td>{escape(item.get('cliente_nome', ''))}</td><td>{escape(numero_orcamento_exibicao(item))}</td><td>{escape(item.get('material_nome', '-'))}</td><td>{len(item.get('itens', [])) or 1}</td><td>{moeda(item.get('valor_total', 0))}</td><td>{_celula_margem_leitura(item)}</td><td>{escape(item.get('status', 'Em análise'))}</td><td><a class='link' href='/emitir_orcamento?id={escape(item.get('numero', ''))}'>PDF</a></td></tr>"
            for item in orcamentos_ordenados
        ) or '<tr><td colspan="8" class="muted">Nenhum orçamento registrado.</td></tr>'
        return pagina_base('/historico', f"<h2>Histórico de orçamentos</h2>{filtro_ordem}<div class='busca-cadastro'><input type='search' data-filtro-local='#lista-historico' placeholder='Buscar cliente, número, material ou status'></div><div class='panel'><table id='lista-historico'><tr><th>Cliente</th><th>Número</th><th>Materiais</th><th>Itens</th><th>Valor</th><th>Margem</th><th>Status</th><th>PDF</th></tr>{linhas_leitura}</table></div>", usuario)
    auditoria = ''.join(
        f"<tr><td>{escape(item.get('data_hora', ''))}</td><td>{escape(item.get('usuario_nome', ''))}</td><td>{escape(item.get('acao', ''))}</td><td>{escape(item.get('entidade', ''))} {escape(item.get('entidade_id', ''))}</td><td>{escape(item.get('detalhes', ''))}</td></tr>"
        for item in reversed(banco_auditoria[-30:])
    ) or '<tr><td colspan="5" class="muted">Nenhuma alteração registrada.</td></tr>'

    return pagina_base(
        "/historico",
        f"""
        <style>.acoes-menu {{ position:absolute; z-index:3; right:0; min-width:280px; max-height:70vh; overflow:auto; padding:12px; border:1px solid #d4ded9; border-radius:6px; background:#fff; box-shadow:0 8px 24px #18231e22; }} details {{ position:relative; }} .acoes-menu form {{ margin-bottom:10px; }} .acoes-menu form:last-child {{ margin-bottom:0; }} .recebimento-historico {{ margin:12px 0; padding:14px; border:1px solid #d5e4dc; border-left:4px solid var(--green); border-radius:9px; background:#f4f8f5; }} .recebimento-historico strong,.recebimento-historico small {{ display:block; margin-bottom:8px; }} .recebimento-historico small {{ color:var(--green-dark); font-weight:700; }} .tag-margem {{ display:inline-block; padding:2px 8px; border-radius:6px; background:#e7f2ec; color:var(--green-dark); font-size:12px; font-weight:700; white-space:nowrap; }} .tag-margem.alta {{ background:#fff2dc; color:#8c5612; border:1px solid #ebd0a0; }} .tag-margem.zero {{ background:#f2f4f3; color:#6b7a74; font-weight:600; }} .margem-valor {{ display:inline-block; margin-top:2px; color:#53645c; font-size:11.5px; font-weight:600; white-space:nowrap; }}</style>
        <h2>Histórico de orçamentos</h2>
        {filtro_ordem}
        <div class="busca-cadastro"><input type="search" data-filtro-local="#lista-historico" placeholder="Buscar cliente, número, material ou status"></div>
        <div class="panel">
            <table id="lista-historico">
                <tr><th>Cliente</th><th>Número</th><th>Materiais</th><th>Itens</th><th>Valor</th><th>Margem</th><th>Status</th><th>PDF</th><th>Ações</th></tr>
                {linhas}
            </table>
        </div>
        <details class="panel auditoria"><summary>Alterações recentes e responsáveis</summary><table><tr><th>Data/hora</th><th>Usuário</th><th>Ação</th><th>Registro</th><th>Detalhes</th></tr>{auditoria}</table></details>
        """,
        usuario,
    )

def renderizar_orcamentos(usuario=None, cliente_selecionado='', baixar='', editar='', sucesso=False, rascunho_id=''):
    orcamento_edicao = next((o for o in banco_orcamentos if o.get('numero') == editar and o.get('ativo', True)), None)
    if orcamento_edicao:
        cliente_selecionado = orcamento_edicao.get('cliente_id', cliente_selecionado)
    dados_edicao_js = json.dumps(orcamento_edicao, ensure_ascii=False).replace('</', '<\\/') if orcamento_edicao else 'null'
    vendedor_id = str((usuario or {}).get('id', ''))
    rascunhos_vendedor = listar_rascunhos_vendedor(usuario)
    rascunho_selecionado = obter_rascunho_vendedor(usuario, rascunho_id) if (rascunho_id and not orcamento_edicao) else None
    if rascunho_selecionado:
        rascunho_id_ativo = rascunho_selecionado['id']
    elif orcamento_edicao:
        rascunho_id_ativo = f"REV-{editar}"
    else:
        rascunho_id_ativo = f"RSC-{secrets.token_hex(4).upper()}"
    rascunho_servidor_js = json.dumps(rascunho_selecionado, ensure_ascii=False).replace('</', '<\\/') if rascunho_selecionado else 'null'
    def _formatar_hora_rascunho(iso_str):
        try:
            dt = datetime.fromisoformat(str(iso_str))
            return dt.strftime('%d/%m às %H:%M')
        except Exception:
            return ''
    cards_rascunhos = ''.join(
        f"""
        <div class="rascunho-card {'ativo' if r['id'] == rascunho_id_ativo else ''}" data-rascunho-card="{escape(r['id'])}">
            <div class="rascunho-card-info">
                <strong>{escape(r.get('cliente_nome') or 'Cliente não selecionado')}{' <span class="rascunho-tag-aberto">Aberto</span>' if r['id'] == rascunho_id_ativo else ''}</strong>
                <small>{int(r.get('qtd_pecas', len(r.get('itens') or [])))} {'peça' if int(r.get('qtd_pecas', len(r.get('itens') or []))) == 1 else 'peças'} · {moeda(r.get('total_estimado', 0))} · Salvo {_formatar_hora_rascunho(r.get('atualizado_em', ''))}</small>
            </div>
            <div class="rascunho-card-acoes">
                <a class="button secondary rascunho-btn" href="/orcamentos?rascunho={escape(r['id'])}">{'Continuando' if r['id'] == rascunho_id_ativo else 'Continuar'}</a>
                <button type="button" class="btn-discreto rascunho-btn descartar-rascunho" data-rascunho-id="{escape(r['id'])}">Descartar</button>
            </div>
        </div>
        """
        for r in rascunhos_vendedor
    )
    painel_rascunhos_html = f"""
        <div class="panel painel-rascunhos" id="painel-rascunhos">
            <div class="painel-rascunhos-head">
                <div>
                    <h3>Em preenchimento <span class="rascunhos-qtd">({len(rascunhos_vendedor)})</span></h3>
                    <small>Visível somente para você ({escape((usuario or {}).get('nome', 'Vendedor'))}). Salvo automaticamente caso a página feche ou a internet caia.</small>
                </div>
                <span class="status-autosave" id="status-autosave">Salvo automaticamente</span>
            </div>
            <div class="lista-rascunhos">{cards_rascunhos}</div>
        </div>
    """ if rascunhos_vendedor else ''
    download_auto = ''
    if baixar and any(o.get('numero') == baixar for o in banco_orcamentos):
        download_auto = f"<iframe src='/emitir_orcamento?id={escape(baixar)}' hidden></iframe><script>history.replaceState(null, '', '/orcamentos');</script>"
    orcamento_gerado = next((o for o in banco_orcamentos if o.get('numero') == baixar), None) if sucesso and baixar else None
    confirmacao_sucesso = f"""
        <div class="modal-sucesso" id="modal-sucesso" role="dialog" aria-modal="true" aria-labelledby="titulo-sucesso">
            <div class="modal-sucesso-conteudo">
                <div class="sucesso-icone" aria-hidden="true">✓</div>
                <h2 id="titulo-sucesso">Orçamento gerado com sucesso</h2>
                <p>Orçamento <strong>{escape(numero_orcamento_exibicao(orcamento_gerado))}</strong> salvo e pronto para consulta.</p>
                <div class="modal-sucesso-acoes"><button type="button" class="secondary" id="fechar-sucesso">Fechar</button><a class="button" href="/orcamentos?novo=1">Novo orçamento</a></div>
            </div>
        </div>
        <script>localStorage.removeItem('orcamento-rascunho-v1');sessionStorage.removeItem('orcamento-rascunho-v1');Object.keys(localStorage).forEach(k => {{ if (k.startsWith('orcamento-rascunho-v2:')) localStorage.removeItem(k); }});document.getElementById('fechar-sucesso').addEventListener('click', () => document.getElementById('modal-sucesso').remove());</script>
    """ if orcamento_gerado else ''
    clientes_opcoes = "".join(
        f"<option value='{escape(cliente['id'])}' {'selected' if cliente['id'] == cliente_selecionado else ''}>{escape(cliente['nome'])}</option>" for cliente in banco_clientes if cliente.get('ativo', True)
    ) or '<option value="">Cadastre um cliente primeiro</option>'

    materiais_opcoes = "".join(
        f"<option value='{escape(material['id'])}' data-unidade='{escape(material.get('unidade', 'm²'))}' data-largura='{float(material.get('largura_m', 0) or 0):.4f}' data-preco='{preco_m2_acabamento(material):.2f}' data-preco-linear='{float(material.get('preco_linear', 0) or 0):.2f}'>{escape(material['nome'])} - {preco_material_exibicao(material)}</option>"
        for material in banco_materiais if material.get('ativo', True) and (material.get('tipo', 'material') == 'material' or (material.get('tipo') == 'acabamento' and material.get('unidade') == 'm² + linear'))
    ) or '<option value="">Cadastre um material ou acabamento primeiro</option>'

    adicionais_opcoes = "".join(
        f"<option value='{escape(adicional['id'])}' data-unidade='{escape(adicional.get('unidade', 'm²'))}' data-base='{escape(adicional.get('material_base_id', ''))}' data-largura='{float(adicional.get('largura_m', 0) or 0):.4f}' data-preco='{preco_m2_acabamento(adicional):.2f}' data-preco-linear='{float(adicional.get('preco_linear', 0) or 0):.2f}'>{escape(adicional['nome'])} - {preco_material_exibicao(adicional)}</option>"
        for adicional in banco_materiais if adicional.get('ativo', True) and adicional.get('tipo') == 'adicional'
    ) + "<option value='' data-unidade='m²' data-base='__peca__' data-largura='0' data-preco='0' data-preco-linear='0'>Personalizado (m² da pedra da peça)</option>"

    acabamentos_opcoes = "".join(
        f"<option value='{escape(acabamento['id'])}' data-largura='{float(acabamento.get('largura_m', 0)):.4f}' data-auxiliar='{1 if acabamento.get('permite_auxiliar') else 0}' data-preco='{preco_m2_acabamento(acabamento):.2f}' data-preco-linear='{float(acabamento.get('preco_linear', 0)):.2f}' data-unidade='{escape(acabamento.get('unidade', 'metro linear'))}'>{escape(acabamento['nome'])} - {preco_material_exibicao(acabamento)}</option>"
        for acabamento in banco_materiais if acabamento.get('ativo', True) and acabamento.get('tipo') in ('acabamento', 'servico')
    ) or '<option value="">Cadastre um acabamento primeiro</option>'

    formas_opcoes = ''.join(
        f"<option value='{escape(forma['id'])}'>{escape(forma['nome'])}</option>"
        for forma in banco_formas_pagamento if forma.get('ativo', True)
    ) or '<option value="">Cadastre uma forma de pagamento no Financeiro</option>'

    if not pode_acessar(usuario, '/orcamentos', escrever=True):
        return pagina_base('/orcamentos', "<h2>Orçamentos</h2><div class='panel'>Acesso somente para consulta. Use a aba Histórico para visualizar pedidos.</div>", usuario)

    return pagina_base(
        "/orcamentos",
        f"""
<style>
            .form-orcamento {{ display: grid; gap: 18px; }}
            .campo-medida {{ min-width: 0; }}
            .medida-ajuda {{ display: flex; flex-wrap: wrap; align-items: center; gap: 8px; margin-top: 6px; padding: 7px 10px; border: 1px solid #cfe2d7; border-radius: 6px; background: #edf6f0; color: #285d46; font-size: 12px; line-height: 1.4; }}
            .medida-ajuda[hidden] {{ display: none; }}
            .medida-ajuda.alerta-cm {{ border-color: #e6be78; background: #fff7e6; color: #7c4d0f; font-weight: 600; }}
            .btn-corrigir-cm {{ width: auto !important; min-height: 26px !important; padding: 3px 10px !important; border: 1px solid #c98a2e !important; border-radius: 6px !important; background: #fff !important; color: #7c4d0f !important; font-size: 11.5px !important; font-weight: 700 !important; cursor: pointer; }}
            .btn-corrigir-cm:hover {{ background: #fef0d2 !important; box-shadow: none !important; }}
            .painel-rascunhos {{ margin-bottom: 16px; border: 1px solid #d5e2db; background: #f8fbf9; }}
            .painel-rascunhos-head {{ display: flex; flex-wrap: wrap; align-items: flex-start; justify-content: space-between; gap: 10px; margin-bottom: 12px; }}
            .painel-rascunhos-head h3 {{ margin: 0; font-size: 15px; color: var(--ink); }}
            .painel-rascunhos-head small {{ display: block; margin-top: 2px; color: var(--muted); font-size: 12px; }}
            .rascunhos-qtd {{ color: var(--green); font-weight: 700; }}
            .status-autosave {{ display: inline-flex; align-items: center; gap: 6px; color: var(--green-dark); font-size: 12px; font-weight: 600; white-space: nowrap; }}
            .status-autosave.offline {{ color: #8c5915; }}
            .status-autosave-inline {{ display: inline-flex; align-items: center; color: var(--muted); font-size: 12px; font-weight: 500; }}
            .status-autosave-inline.salvo {{ color: var(--green-dark); }}
            .status-autosave-inline.offline {{ color: #8c5915; }}
            .lista-rascunhos {{ display: grid; gap: 8px; }}
            .rascunho-card {{ display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 10px; padding: 10px 14px; border: 1px solid #dbe4df; border-radius: 10px; background: #fff; }}
            .rascunho-card.ativo {{ border-color: #276b58; background: #f2f8f5; }}
            .rascunho-card-info strong {{ display: flex; flex-wrap: wrap; align-items: center; gap: 8px; font-size: 13.5px; color: var(--ink); }}
            .rascunho-card-info small {{ display: block; margin-top: 2px; color: var(--muted); font-size: 12px; }}
            .rascunho-tag-aberto {{ display: inline-flex; align-items: center; padding: 2px 7px; border-radius: 999px; background: #dff0e8; color: var(--green-dark); font-size: 10.5px; font-weight: 700; }}
            .rascunho-card-acoes {{ display: flex; align-items: center; gap: 8px; }}
            .rascunho-btn {{ width: auto !important; min-height: 34px !important; padding: 6px 12px !important; font-size: 12.5px !important; text-decoration: none; display: inline-flex; align-items: center; justify-content: center; }}
            .alternar-visualizacao {{ display: inline-flex; align-items: center; gap: 2px; padding: 3px; border: 1px solid #d5e0da; border-radius: 9px; background: #f4f7f5; }}
            .alternar-visualizacao button {{ width: auto; min-height: 30px; padding: 4px 11px; border: 0; border-radius: 6px; background: transparent; color: #5c6d66; font-size: 12px; font-weight: 600; display: inline-flex; align-items: center; gap: 6px; white-space: nowrap; transition: background .15s ease, color .15s ease, box-shadow .15s ease; }}
            .alternar-visualizacao button svg {{ width: 14px; height: 14px; flex: none; stroke: currentColor; fill: none; stroke-width: 2; stroke-linecap: round; stroke-linejoin: round; }}
            .alternar-visualizacao button.ativo {{ background: #fff; color: var(--green-dark); box-shadow: 0 1px 3px #15251e1a; }}
            .alternar-visualizacao button:hover:not(.ativo) {{ color: var(--ink); background: #e8efeb; box-shadow: none; }}
            .itens-topo-acoes .btn-icone {{ display: inline-flex; align-items: center; gap: 6px; white-space: nowrap; }}
            .itens-topo-acoes .btn-icone svg, .pagamento-topo .btn-icone svg {{ width: 14px; height: 14px; flex: none; stroke: currentColor; fill: none; stroke-width: 2; stroke-linecap: round; stroke-linejoin: round; }}
            .pagamento-topo .btn-icone {{ width: auto; min-height: 34px; padding: 6px 12px; font-size: 12.5px; display: inline-flex; align-items: center; gap: 6px; }}
            .grupo-ambiente-cabecalho {{ display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 8px; margin-top: 6px; padding: 10px 14px; border: 1px solid #cfe0d8; border-radius: 9px; background: #eef5f1; color: var(--green-dark); font-size: 13px; font-weight: 700; cursor: pointer; user-select: none; }}
            .grupo-ambiente-cabecalho:hover {{ background: #e3efe9; }}
            .grupo-ambiente-meta {{ font-weight: 600; color: #466055; font-size: 12.5px; }}
            .item-orcamento.grupo-recolhido {{ display: none !important; }}
            .grid-peca-principal-3 {{ display: grid; grid-template-columns: minmax(180px, 1.2fr) minmax(140px, .8fr) minmax(200px, 1.3fr); gap: 12px; }}
            @media (max-width: 980px) {{ .grid-peca-principal-3 {{ grid-template-columns: 1fr; }} }}
            .pagamento-topo {{ display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 10px; margin-bottom: 8px; }}
            .pagamento-topo h3 {{ margin: 0; }}
            .atalhos-entrada {{ display: flex; flex-wrap: wrap; gap: 6px; margin-top: 6px; }}
            .atalhos-entrada button {{ width: auto; min-height: 28px; padding: 3px 9px; border: 1px solid #d5e0da; border-radius: 6px; background: #f4f7f5; color: var(--green-dark); font-size: 11.5px; font-weight: 700; }}
            .atalhos-entrada button:hover {{ background: #e1eee7; box-shadow: none; }}
            .toast-desfazer {{ position: fixed; left: 50%; bottom: 78px; transform: translateX(-50%); z-index: 95; display: flex; align-items: center; gap: 12px; max-width: calc(100vw - 24px); padding: 11px 16px; border-radius: 10px; background: #1d302a; color: #f6faf7; font-size: 13px; font-weight: 600; box-shadow: 0 12px 32px #10201955; }}
            .toast-desfazer[hidden] {{ display: none; }}
            .toast-desfazer .btn-desfazer {{ width: auto; min-height: 30px; padding: 4px 12px; border: 0; border-radius: 6px; background: #3c9b7e; color: #fff; font-size: 12.5px; font-weight: 700; }}
            .toast-desfazer .btn-desfazer:hover {{ background: #47b08f; box-shadow: none; }}
            .toast-desfazer .btn-fechar-toast {{ width: 26px; min-height: 26px; padding: 0; border: 0; border-radius: 6px; background: transparent; color: #c8dcd2; font-size: 18px; line-height: 1; }}
            .toast-desfazer .btn-fechar-toast:hover {{ background: #ffffff1a; box-shadow: none; }}
            .item-ambiente-badge {{ display: inline-flex; align-items: center; padding: 2px 7px; border-radius: 6px; background: #e7f1ec; color: #276b58; font-size: 11px; font-weight: 700; margin-right: 4px; }}
            .campo-select-busca {{ display: grid; grid-template-columns: minmax(120px, .75fr) minmax(180px, 1.25fr); gap: 8px; }}
            .itens-topo {{ display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 10px; padding-bottom: 6px; border-bottom: 1px solid #e7ece9; }}
            .itens-topo h3 {{ margin: 0; }}
            .itens-topo-acoes {{ display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }}
            .itens-topo-acoes button {{ width: auto; min-height: 36px; padding: 7px 14px; font-size: 13px; }}
            .btn-discreto {{ background: #eef3f0 !important; color: #364b42 !important; border: 1px solid #d5e0da !important; }}
            .btn-discreto:hover {{ background: #e1ebe6 !important; box-shadow: none !important; }}
            #itens-orcamento {{ display: flex; flex-direction: column; gap: 10px; }}
            .item-orcamento {{ min-width: 0; margin: 0; border: 1px solid #dbe4df; border-left: 4px solid #276b58; border-radius: 10px; background: #fff; box-shadow: 0 3px 12px #1d342808; overflow: hidden; transition: border-color .15s ease; }}
            .item-orcamento.recolhido {{ border-left-color: #7ea696; background: #fafcfb; }}
            .item-cabecalho {{ display: flex; align-items: center; justify-content: space-between; gap: 12px; padding: 12px 16px; cursor: pointer; background: #f8fbf9; border-bottom: 1px solid #e7ece9; }}
            .item-orcamento.recolhido .item-cabecalho {{ border-bottom: 0; background: #f3f7f4; }}
            .item-orcamento.recolhido .item-cabecalho:hover {{ background: #ebf2ee; }}
            .item-titulo-wrap {{ min-width: 0; display: grid; gap: 3px; }}
            .item-titulo-wrap h3 {{ min-width: 0; margin: 0; color: var(--green-dark); font-size: 15px; overflow-wrap: anywhere; }}
            .item-resumo-barra {{ color: #5b6d65; font-size: 12.5px; line-height: 1.35; overflow: hidden; text-overflow: ellipsis; }}
            .item-resumo-barra strong {{ color: var(--green-dark); }}
            .item-cabecalho-acoes {{ display: flex; align-items: center; gap: 8px; flex: none; }}
            .controle-quantidade {{ display: inline-flex; align-items: center; background: #fff; border: 1px solid #d5e0da; border-radius: 6px; overflow: hidden; height: 32px; }}
            .controle-quantidade button {{ width: 30px; height: 100%; min-height: unset; padding: 0; background: transparent; color: var(--green); border: none; border-radius: 0; font-size: 17px; font-weight: bold; cursor: pointer; display: flex; align-items: center; justify-content: center; transition: background .15s; }}
            .controle-quantidade button:hover {{ background: #e8f2ed; box-shadow: none; }}
            .controle-quantidade span {{ width: 30px; text-align: center; font-weight: 700; font-size: 13.5px; color: var(--ink); border-left: 1px solid #d5e0da; border-right: 1px solid #d5e0da; line-height: 30px; }}
            .item-cabecalho button.alternar-item, .item-cabecalho button.duplicar-item, .item-cabecalho button.remover-item {{ width: auto; min-height: 32px; height: 32px; padding: 0 11px; font-size: 12.5px; display: inline-flex; align-items: center; justify-content: center; }}
            .item-cabecalho button.duplicar-item {{ background: #fff; color: var(--green-dark); border: 1px solid #d5e0da; }}
            .item-cabecalho button.duplicar-item:hover {{ background: #edf4f0; box-shadow: none; }}
            .busca-pecas-wrap {{ display: flex; flex-wrap: wrap; align-items: center; gap: 10px; }}
            .busca-pecas-wrap input {{ flex: 1 1 260px; max-width: 460px; min-height: 38px; }}
            .busca-pecas-wrap button {{ width: auto; min-height: 36px; padding: 6px 12px; font-size: 12px; }}
            .busca-pecas-info {{ color: var(--muted); font-size: 12.5px; }}
            .busca-pecas-vazio {{ padding: 18px; border: 1px dashed #d5e0da; border-radius: 10px; background: #fafcfb; color: var(--muted); text-align: center; font-size: 13px; }}
            .item-orcamento.filtrado-fora {{ display: none !important; }}
            .item-corpo {{ padding: 16px; display: grid; gap: 14px; }}
            .item-orcamento.recolhido .item-corpo {{ display: none; }}
            .grid-peca-principal {{ display: grid; grid-template-columns: minmax(220px, 1fr) minmax(280px, 1.4fr); gap: 12px; align-items: end; }}
            .grid-peca-medidas {{ display: grid; grid-template-columns: minmax(140px, .8fr) minmax(140px, .8fr) minmax(200px, 1.4fr); gap: 12px; align-items: start; }}
            .acabamentos, .complementos {{ margin-top: 2px; padding-top: 12px; border-top: 1px dashed #dde5e0; }}
            .acabamento-cabecalho {{ display: flex; align-items: center; justify-content: space-between; gap: 10px; flex-wrap: wrap; margin-bottom: 8px; }}
            .acabamento-cabecalho h4 {{ margin: 0; font-size: 13.5px; color: #364941; }}
            .acabamento-cabecalho button {{ width: auto; min-height: 34px; padding: 6px 14px; font-size: 12.5px; }}
            .lista-complementos, .lista-acabamentos {{ display: grid; gap: 8px; }}
            
            /* Cabeçalho e corpo recolhível para adicionais e acabamentos */
            .complemento-linha, .acabamento-linha {{
                border: 1px solid #d5e0da;
                border-radius: 8px;
                background: #f8fbf9;
                overflow: hidden;
            }}
            .complemento-linha.recolhido, .acabamento-linha.recolhido {{
                background: #f3f7f4;
            }}
            .sub-cabecalho {{
                display: flex;
                align-items: center;
                justify-content: space-between;
                gap: 10px;
                padding: 8px 12px;
                background: #f0f5f2;
                border-bottom: 1px solid #e0e7e3;
                cursor: pointer;
                user-select: none;
            }}
            .complemento-linha.recolhido .sub-cabecalho,
            .acabamento-linha.recolhido .sub-cabecalho {{
                border-bottom: 0;
            }}
            .complemento-linha.recolhido .sub-cabecalho:hover,
            .acabamento-linha.recolhido .sub-cabecalho:hover {{
                background: #e7f0eb;
            }}
            .acabamento-linha.acabamento-aux .sub-cabecalho {{
                background: #fff1d4;
                border-bottom-color: #ebd3a1;
            }}
            .sub-titulo-wrap {{ min-width: 0; display: grid; gap: 1px; }}
            .sub-titulo-wrap strong {{ font-size: 12.5px; color: var(--green-dark); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }}
            .sub-resumo {{ font-size: 11.5px; color: #5b6d65; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }}
            .sub-resumo strong {{ color: var(--green-dark); }}
            .sub-cabecalho-acoes {{ display: flex; align-items: center; gap: 6px; flex: none; }}
            .sub-cabecalho-acoes .alternar-sub {{
                width: auto !important;
                min-width: 0 !important;
                min-height: 28px !important;
                height: 28px !important;
                padding: 0 10px !important;
                font-size: 11.5px !important;
                font-weight: 600;
            }}
            .sub-cabecalho-acoes .remover-complemento,
            .sub-cabecalho-acoes .remover-acabamento {{
                width: 28px !important;
                min-width: 28px !important;
                min-height: 28px !important;
                height: 28px !important;
                padding: 0 !important;
                font-size: 12px !important;
                display: grid;
                place-items: center;
            }}
            .sub-corpo {{
                display: grid;
                grid-template-columns: minmax(0, 1.35fr) minmax(0, 1fr);
                align-items: start;
                gap: 12px;
                padding: 12px 14px 14px;
            }}
            .complemento-linha.recolhido .sub-corpo,
            .acabamento-linha.recolhido .sub-corpo {{
                display: none;
            }}
            .complemento-linha.com-largura .sub-corpo,
            .acabamento-linha.com-largura .sub-corpo {{
                grid-template-columns: repeat(3, minmax(0, 1fr));
            }}
            .complemento-linha .sub-corpo > div:nth-child(1),
            .acabamento-linha .sub-corpo > div:nth-child(1) {{
                grid-column: 1 / 2;
            }}
            .complemento-linha .sub-corpo > div:nth-child(2),
            .acabamento-linha .sub-corpo > div:nth-child(2) {{
                grid-column: 2 / 3;
            }}
            .complemento-linha.com-largura .sub-corpo > div:nth-child(1),
            .acabamento-linha.com-largura .sub-corpo > div:nth-child(1) {{
                grid-column: 1 / 3;
            }}
            .complemento-linha.com-largura .sub-corpo > div:nth-child(2),
            .acabamento-linha.com-largura .sub-corpo > div:nth-child(2) {{
                grid-column: 3 / 4;
            }}
            .btn-alternar-secao {{
                width: auto !important;
                min-height: 28px !important;
                height: 28px !important;
                padding: 0 11px !important;
                font-size: 11.5px !important;
                font-weight: 600;
            }}
            .btn-alternar-secao[hidden] {{ display: none !important; }}
            .complementos.secao-recolhida .lista-complementos,
            .acabamentos.secao-recolhida .lista-acabamentos {{
                display: none;
            }}
            .titulo-secao-wrap {{ display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }}
            .resumo-secao-recolhida {{ color: var(--green-dark); font-size: 12px; font-weight: 700; }}
            .resumo-secao-recolhida[hidden] {{ display: none; }}

            /* Destaque visual no Subtotal para leitura rápida */
            .complemento-subtotal, .acabamento-subtotal {{
                background: #eef5f1 !important;
                border-color: #c5d9ce !important;
                color: var(--green-dark) !important;
                font-weight: 700;
            }}

            /* Garante que nenhum campo estoure o limite da grade */
            .sub-corpo > div,
            .complemento-linha select, .acabamento-linha select,
            .complemento-linha input, .acabamento-linha input {{
                min-width: 0;
                max-width: 100%;
            }}

            .acabamento-linha {{ border-color: #e6eae7; background: #fbfcfb; }}
            .complemento-linha .remover-complemento, .acabamento-linha .remover-acabamento {{ align-self: end; }}
            .lado-wrap {{ display: grid; gap: 6px; }}
            .medida-auto {{ background: #f1f6f3 !important; color: #1f543f; font-weight: 650; }}
            .formula-lado {{ display: block; margin-top: 4px; color: #47735d; font-size: 11px; font-weight: 600; }}
            .formula-lado:empty {{ display: none; }}
            .complemento-linha button, .acabamento-linha button {{ width: auto; min-width: 38px; min-height: 40px; padding: 8px 10px; }}
            .acabamento-extra {{ grid-column: 1 / -1; }}
            .acabamento-extra button {{ min-height: 32px; font-size: 12px; }}
            .acabamento-linha.acabamento-aux {{ margin-left: 24px; background: #fff8eb; border: 1px solid #e8c98f; border-left: 4px solid #b77936; }}
            .aux-titulo {{ padding: 6px 12px 0; background: #fff1d4; font-size: 11.5px; font-weight: 700; color: #8a5a1f; }}
            .item-calculo {{ display: flex; justify-content: space-between; align-items: center; gap: 12px; padding-top: 12px; border-top: 1px solid #e7ece9; color: #53645c; font-size: 12.5px; }}
            .total-orcamento {{ padding: 14px 18px; border: 1px solid #cbded3; border-radius: 8px; background: #edf4ef; text-align: right; font-size: 18px; font-weight: 700; }}
            .total-orcamento strong {{ color: var(--green); }}
            .secao-orcamento {{ padding: 18px; border: 1px solid #e1e8e4; border-radius: 8px; background: #fff; }}
            .pagamento-grid {{ display: grid; grid-template-columns: minmax(220px, 1.4fr) minmax(180px, .8fr) minmax(180px, .8fr); gap: 14px; align-items: end; }}
            .resumo-pagamento {{ display: flex; justify-content: flex-end; gap: 32px; padding-top: 14px; color: #53645c; }}
            .resumo-pagamento strong {{ color: var(--green); }}
            .desconto-gordura {{ display: grid; grid-template-columns: minmax(180px, 1fr) minmax(180px, 1fr); gap: 14px; align-items: end; margin: 14px 0; }}
            .gordura-interna {{ margin: 10px 0 14px; }}
            .gordura-interna summary {{ color: #66756f; cursor: pointer; font-size: 12px; font-weight: 600; }}
            .desconto-resumo {{ margin-top: 10px; text-align: right; color: #53645c; font-size: 13px; }}
            .acoes-orcamento {{ display: flex; justify-content: flex-end; align-items: center; gap: 16px; }}
            .acoes-orcamento button {{ width: auto; min-width: 190px; }}
            .orcamento-topo {{ display: flex; align-items: center; justify-content: space-between; gap: 12px; }}
            .orcamento-topo h2 {{ margin: 0; }}
            .orcamento-topo a.button, .modal-sucesso-acoes a.button {{ display: inline-flex; align-items: center; justify-content: center; min-height: 40px; padding: 10px 12px; border: 0; border-radius: 9px; background: #537b69; color: #fff; font: inherit; font-size: 14px; font-weight: 650; line-height: 20px; text-decoration: none; white-space: nowrap; cursor: pointer; transition: background .15s ease, transform .15s ease, box-shadow .15s ease; }}
            .orcamento-topo a.button:hover, .modal-sucesso-acoes a.button:hover {{ background: var(--green-dark); box-shadow: 0 4px 12px #1d514322; }}
            .orcamento-topo a.button:active, .modal-sucesso-acoes a.button:active {{ transform: scale(.985); }}
            .orcamento-topo a.button:focus-visible, .modal-sucesso-acoes a.button:focus-visible {{ outline: 3px solid #78ad91; outline-offset: 2px; }}
            .modal-sucesso {{ position: fixed; inset: 0; z-index: 1000; display: grid; place-items: center; padding: 20px; background: #10251dcc; animation: aparecer .18s ease-out; }}
            .modal-sucesso-conteudo {{ width: min(100%, 430px); padding: 30px; border-radius: 8px; background: #fff; box-shadow: 0 20px 70px #0005; text-align: center; }}
            .sucesso-icone {{ display: grid; place-items: center; width: 52px; height: 52px; margin: 0 auto 14px; border-radius: 50%; background: #e6f3eb; color: #276b58; font-size: 30px; font-weight: 700; }}
            .modal-sucesso-conteudo h2 {{ margin: 0 0 8px; font-size: 21px; }}
            .modal-sucesso-conteudo p {{ margin: 0; color: #596961; }}
            .modal-sucesso-acoes {{ display: flex; justify-content: center; gap: 10px; margin-top: 24px; }}
            .modal-sucesso-acoes button, .modal-sucesso-acoes a {{ width: auto; min-width: 130px; }}
            .btn-add-final-lista {{ display: flex; justify-content: flex-end; margin-top: 8px; }}
            .btn-add-final-lista button {{ width: auto; min-height: 36px; padding: 6px 14px; font-size: 12.5px; }}
            .btn-add-peca-rodape {{ display: flex; justify-content: flex-end; margin-top: 4px; }}
            .btn-add-peca-rodape button {{ width: auto; min-height: 42px; padding: 8px 18px; border: 1px dashed #6fa08d; background: #f2f8f5; color: var(--green-dark); font-size: 13.5px; }}
            .btn-add-peca-rodape button:hover {{ background: #e3f1ea; box-shadow: none; }}
            body:has(.barra-fixa-orcamento) .conteudo {{ padding-bottom: 108px; }}
            .barra-fixa-orcamento {{ position: fixed; right: 0; bottom: 0; left: 248px; z-index: 40; display: flex; align-items: center; justify-content: space-between; gap: 12px; padding: 11px 34px; border-top: 1px solid #d6e0db; background: #fffffff5; backdrop-filter: blur(12px); box-shadow: 0 -6px 24px #15251e12; }}
            @media (max-width: 900px) {{ .barra-fixa-orcamento {{ left: 210px; padding: 11px 24px; }} }}
            .barra-fixa-info {{ color: #53645c; font-size: 13px; }}
            .barra-fixa-info strong {{ color: var(--green-dark); }}
            .barra-fixa-acoes {{ display: flex; align-items: center; gap: 8px; flex: none; }}
            .barra-fixa-acoes button {{ width: auto; min-height: 38px; padding: 7px 14px; font-size: 13px; white-space: nowrap; }}
            .item-erro-flag {{ display: inline-flex; align-items: center; gap: 4px; margin-left: 8px; color: #b43c32; font-size: 11.5px; font-weight: 700; }}
            .item-orcamento.com-erro {{ border-color: #dfa8a2; border-left-color: #b43c32; }}
            .item-orcamento.destaque-revisao {{ border-color: var(--green); box-shadow: 0 0 0 3px #276b582b; }}
            .validacao-backdrop {{ display: none; position: fixed; inset: 0; z-index: 120; align-items: center; justify-content: center; padding: 14px; background: #18231e88; backdrop-filter: blur(2px); }}
            .validacao-backdrop.visible {{ display: flex; }}
            .validacao-modal {{ display: flex; flex-direction: column; width: min(640px, calc(100vw - 24px)); max-height: 86vh; overflow: hidden; border: 1px solid #d4ded9; border-radius: 12px; background: #fff; box-shadow: 0 24px 70px #10201955; }}
            .validacao-head {{ display: flex; align-items: center; justify-content: space-between; gap: 16px; padding: 16px 20px; border-bottom: 1px solid var(--line); background: #fff; }}
            .validacao-head h3 {{ margin: 0; font-size: 16px; color: var(--ink); }}
            .validacao-head p {{ margin: 3px 0 0; color: var(--muted); font-size: 12.5px; }}
            .validacao-body {{ flex: 1; overflow-y: auto; padding: 16px 20px; display: grid; gap: 10px; }}
            .validacao-card {{ padding: 13px 14px; border: 1px solid #e6c4bf; border-radius: 10px; background: #fff8f7; display: grid; gap: 8px; }}
            .validacao-card.excesso {{ border-color: #e6be78; background: #fffaf0; }}
            .validacao-card.resolvido {{ border-color: #cfe2d7; background: #f3f9f5; }}
            .validacao-card-topo {{ display: flex; align-items: flex-start; justify-content: space-between; gap: 10px; }}
            .validacao-card-topo strong {{ display: block; color: var(--ink); font-size: 13.5px; }}
            .validacao-card-topo small {{ display: block; margin-top: 2px; color: #53645c; font-size: 12.5px; line-height: 1.35; }}
            .validacao-ver-item {{ width: auto; min-height: 30px; padding: 4px 10px; border: 1px solid #d5e0da; background: #fff; color: var(--green-dark); font-size: 11.5px; white-space: nowrap; flex: none; }}
            .validacao-ver-item:hover {{ background: #edf4f0; box-shadow: none; }}
            .validacao-controle {{ display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }}
            .validacao-controle input, .validacao-controle select {{ flex: 1 1 220px; min-height: 40px; }}
            .validacao-atalho {{ width: auto; min-height: 40px; padding: 6px 12px; font-size: 12px; white-space: nowrap; }}
            .validacao-foot {{ display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 10px; padding: 13px 20px; border-top: 1px solid var(--line); background: #f8faf9; }}
            .validacao-foot-acoes {{ display: flex; gap: 8px; }}
            .validacao-foot-acoes button {{ width: auto; min-height: 40px; padding: 8px 16px; font-size: 13px; white-space: nowrap; }}
            .validacao-foot-acoes button[disabled] {{ background: #9eb3aa; cursor: not-allowed; }}
            @media (max-width: 700px) {{
                .barra-fixa-orcamento {{ left: 0; flex-direction: column; align-items: stretch; padding: 10px 16px; }}
                .barra-fixa-acoes {{ display: flex; }} .barra-fixa-acoes button {{ width: 100%; }}
            }}
            @keyframes aparecer {{ from {{ opacity: 0; }} to {{ opacity: 1; }} }}
            @media (max-width: 900px) {{
                .grid-peca-principal, .grid-peca-medidas {{ grid-template-columns: 1fr; }}
                .campo-select-busca {{ grid-template-columns: 1fr; }}
                .sub-corpo, .complemento-linha.com-largura .sub-corpo, .acabamento-linha.com-largura .sub-corpo {{ grid-template-columns: 1fr 1fr; }}
            }}
            @media (max-width: 700px) {{
                .sub-corpo, .pagamento-grid {{ grid-template-columns: 1fr 1fr; }}
                .acabamento-linha button, .complemento-linha button {{ width: 100%; }}
                .item-cabecalho {{ flex-direction: column; align-items: stretch; }}
                .item-cabecalho-acoes {{ justify-content: flex-end; }}
                .resumo-pagamento {{ justify-content: space-between; gap: 12px; }}
                .acoes-orcamento button {{ width: 100%; }}
            }}
        </style>        
        <div class="orcamento-topo">
            <div>
                <h2>{'Revisão de orçamento ' + escape(editar) if orcamento_edicao else 'Criação de orçamento'}</h2>
                <span class="status-autosave-inline" id="status-autosave-topo">Salvamento automático ativo · privado do vendedor</span>
            </div>
            {'' if orcamento_edicao else '<a class="button secondary" href="/orcamentos?novo=1">+ Novo orçamento</a>'}
        </div>
        {painel_rascunhos_html}
        <datalist id="lista-ambientes-cmg">
            <option value="Cozinha"></option>
            <option value="Banheiro social"></option>
            <option value="Suíte master"></option>
            <option value="Lavabo"></option>
            <option value="Área gourmet"></option>
            <option value="Lavanderia"></option>
            <option value="Escada"></option>
            <option value="Piso / Soleira"></option>
            <option value="Varanda"></option>
            <option value="Sala"></option>
            <option value="Escritório"></option>
            <option value="Quarto"></option>
        </datalist>
        <div class="panel" id="topo-orcamento">
            <form method="POST" action="/salvar_orcamento" id="form-orcamento" class="form-orcamento" novalidate>
                <input type="hidden" name="orcamento_numero" value="{escape(editar) if orcamento_edicao else ''}">
                <input type="hidden" name="rascunho_id" id="rascunho-id-input" value="{escape(rascunho_id_ativo)}">
                    <div><label>1. Cliente</label><div class="campo-select-busca"><input type="search" class="busca-select" id="busca-cliente" placeholder="Pesquisar cliente..."><select name="cliente_id" required>{clientes_opcoes}</select></div></div>
                    <div class="itens-topo">
                        <h3>2. Peças e serviços</h3>
                        <div class="itens-topo-acoes">
                            <div class="alternar-visualizacao" role="group" aria-label="Modo de visualização">
                                <button type="button" class="ativo" id="modo-lista"><svg viewBox="0 0 24 24" aria-hidden="true"><line x1="8" y1="6" x2="21" y2="6"/><line x1="8" y1="12" x2="21" y2="12"/><line x1="8" y1="18" x2="21" y2="18"/><line x1="3" y1="6" x2="3.01" y2="6"/><line x1="3" y1="12" x2="3.01" y2="12"/><line x1="3" y1="18" x2="3.01" y2="18"/></svg><span>Lista</span></button>
                                <button type="button" id="modo-ambiente"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12.83 2.18a2 2 0 0 0-1.66 0L2.6 6.08a1 1 0 0 0 0 1.83l8.58 3.91a2 2 0 0 0 1.66 0l8.58-3.9a1 1 0 0 0 0-1.83z"/><path d="M2 12a1 1 0 0 0 .58.91l8.6 3.91a2 2 0 0 0 1.65 0l8.58-3.9A1 1 0 0 0 22 12"/><path d="M2 17a1 1 0 0 0 .58.91l8.6 3.91a2 2 0 0 0 1.65 0l8.58-3.9A1 1 0 0 0 22 17"/></svg><span>Por ambiente</span></button>
                            </div>
                            <button type="button" class="btn-discreto btn-icone" id="recolher-todos"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="m18 15-6-6-6 6"/></svg><span>Recolher todas</span></button>
                            <button type="button" class="btn-discreto btn-icone" id="expandir-todos"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="m6 9 6 6 6-6"/></svg><span>Expandir todas</span></button>
                            <button type="button" class="btn-discreto btn-icone" id="ir-pagamento"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 5v14"/><path d="m19 12-7 7-7-7"/></svg><span>Ir para pagamento</span></button>
                        </div>
                    </div>
                    <div class="busca-pecas-wrap">
                        <input type="search" id="busca-pecas" placeholder="Buscar peça por nome, número, pedra, adicional ou acabamento..." autocomplete="off">
                        <button type="button" class="btn-discreto" id="limpar-busca-pecas" hidden>Limpar</button>
                        <small class="busca-pecas-info" id="busca-pecas-info" aria-live="polite"></small>
                    </div>
                    <div id="itens-orcamento"></div>
                    <div class="busca-pecas-vazio" id="busca-pecas-vazio" hidden>Nenhuma peça encontrada para essa busca.</div>
                    <div class="btn-add-peca-rodape"><button type="button" id="adicionar-item-rodape">+ Adicionar peça</button></div>
                    <div class="total-orcamento">Subtotal dos itens: <strong id="subtotal-orcamento">R$ 0,00</strong></div>
                    <section class="secao-orcamento" id="secao-pagamento">
                    <div class="pagamento-topo">
                        <h3>3. Pagamento</h3>
                        <button type="button" class="btn-discreto btn-icone" id="voltar-topo"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="m5 12 7-7 7 7"/><path d="M12 19V5"/></svg><span>Voltar ao topo</span></button>
                    </div>
                    <div class="pagamento-grid">
                        <div><label>Forma de pagamento</label><select name="forma_pagamento_id" required>{formas_opcoes}</select></div>
                        <div>
                            <label>Entrada (R$)</label>
                            <input type="number" name="entrada_valor" min="0" step="0.01" value="{float(orcamento_edicao.get('entrada_valor', 0)) if orcamento_edicao else 0:.2f}" required>
                            <div class="atalhos-entrada" aria-label="Atalhos de porcentagem da entrada">
                                <button type="button" data-entrada-pct="0">0%</button>
                                <button type="button" data-entrada-pct="30">30%</button>
                                <button type="button" data-entrada-pct="50">50%</button>
                                <button type="button" data-entrada-pct="100">100%</button>
                            </div>
                        </div>
                        <div><label>Prazo de entrega (dias)</label><input type="number" name="prazo_entrega_dias" min="1" step="1" value="{int(orcamento_edicao.get('prazo_entrega_dias', 6)) if orcamento_edicao else 6}" required></div>
                    </div>
                    <div class="desconto-gordura">
                        <div><label>Desconto (%)</label><input type="number" name="desconto_percentual" min="0" max="100" step="0.01" value="{float(orcamento_edicao.get('desconto_percentual', 0)) if orcamento_edicao else 0}"></div>
                        <div class="desconto-resumo">Desconto: <strong id="valor-desconto">R$ 0,00</strong></div>
                    </div>
                    <details class="gordura-interna" {'open' if orcamento_edicao and orcamento_edicao.get('gordura_percentual', 0) else ''}><summary>Gordura interna</summary><div><label>Margem adicional (%)</label><input type="number" name="gordura_percentual" min="0" step="0.01" value="{float(orcamento_edicao.get('gordura_percentual', 0)) if orcamento_edicao else 0}"><small style="display:block;margin-top:4px;color:#66756f;font-size:11.5px;">Sem limite de 100% — distribuída proporcionalmente em cada peça, adicional, acabamento e valor unitário no PDF.</small></div></details>
                    <div class="total-orcamento">Total do orçamento: <strong id="total-orcamento">R$ 0,00</strong></div>
                    <div class="resumo-pagamento"><span>Entrada: <strong id="entrada-prevista">R$ 0,00</strong></span><span>Saldo na entrega: <strong id="saldo-entrega">R$ 0,00</strong></span></div>
                    </section>
                    <section class="secao-orcamento"><label>Observações gerais (opcional)</label><textarea name="observacoes" placeholder="Prazo, condições ou detalhes do pedido">{escape(orcamento_edicao.get('observacoes', '')) if orcamento_edicao else ''}</textarea></section>
                    <div class="acoes-orcamento">{"<a class='link' href='/historico'>Cancelar revisão</a>" if orcamento_edicao else ''}<button type="submit">{'Salvar revisão e baixar PDF' if orcamento_edicao else 'Gerar orçamento'}</button></div>
                    <div class="barra-fixa-orcamento" aria-label="Atalhos do orçamento">
                        <div class="barra-fixa-info"><span id="barra-qtd-pecas">1 peça</span> · Total: <strong id="barra-total-orcamento">R$ 0,00</strong></div>
                        <div class="barra-fixa-acoes">
                            <button type="submit">{'Salvar revisão' if orcamento_edicao else 'Gerar orçamento'}</button>
                        </div>
                    </div>
                </form>
        </div>
        {download_auto}
        {confirmacao_sucesso}
        <div class="validacao-backdrop" id="validacao-backdrop" role="dialog" aria-modal="true" aria-labelledby="validacao-titulo" aria-hidden="true">
            <div class="validacao-modal">
                <div class="validacao-head">
                    <div>
                        <h3 id="validacao-titulo">Revisão necessária antes de gerar</h3>
                        <p id="validacao-subtitulo">Corrija os campos abaixo sem perder o orçamento.</p>
                    </div>
                    <button type="button" class="action-menu-close" id="validacao-fechar" aria-label="Fechar revisão">×</button>
                </div>
                <div class="validacao-body" id="validacao-lista"></div>
                <div class="validacao-foot">
                    <div class="barra-fixa-info">Total atual: <strong id="validacao-total">R$ 0,00</strong></div>
                    <div class="validacao-foot-acoes">
                        <button type="button" class="btn-discreto" id="validacao-voltar">Voltar ao orçamento</button>
                        <button type="button" id="validacao-confirmar">Confirmar e gerar orçamento</button>
                    </div>
                </div>
            </div>
        </div>
        <div class="toast-desfazer" id="toast-desfazer" role="status" aria-live="polite" hidden>
            <span id="toast-desfazer-msg">Item removido.</span>
            <button type="button" class="btn-desfazer" id="btn-desfazer-acao">Desfazer</button>
            <button type="button" class="btn-fechar-toast" id="btn-fechar-toast" aria-label="Fechar aviso">×</button>
        </div>
        <script>
            const dadosEdicao = {dados_edicao_js};
            const rascunhoServidor = {rascunho_servidor_js};
            const vendedorAtualId = {json.dumps(vendedor_id, ensure_ascii=False)};
            const rascunhoIdInicial = {json.dumps(rascunho_id_ativo, ensure_ascii=False)};
        </script>
        <template id="item-template">
            <div class="item-orcamento">
                <div class="item-cabecalho">
                    <div class="item-titulo-wrap">
                        <h3>Item</h3>
                        <span class="item-resumo-barra"></span>
                    </div>
                    <div class="item-cabecalho-acoes">
                        <div class="controle-quantidade" title="Quantidade de peças idênticas">
                            <button type="button" class="qtd-menos">−</button>
                            <span class="qtd-valor">1</span>
                            <button type="button" class="qtd-mais">+</button>
                        </div>
                        <input type="hidden" name="item_quantidade_pecas" class="item-quantidade-pecas" value="1">
                        <button type="button" class="btn-discreto alternar-item">Recolher</button>
                        <button type="button" class="duplicar-item" title="Duplicar peça com adicionais e acabamentos">Duplicar</button>
                        <button type="button" class="warning remover-item" title="Remover item">Remover</button>
                    </div>
                </div>
                <div class="item-corpo">
                    <div class="grid-peca-principal-3">
                        <div><label>Nome da peça</label><input type="text" name="item_descricao" placeholder="Ex.: Bancada da cozinha ou rodapé" required></div>
                        <div><label>Ambiente (opcional)</label><input type="text" name="item_ambiente" list="lista-ambientes-cmg" placeholder="Ex.: Cozinha, Banheiro..."></div>
                        <div><label>Pedra ou rodapé</label><div class="campo-select-busca"><input type="search" class="busca-select busca-material" placeholder="Pesquisar..."><select name="item_material_id" required>{materiais_opcoes}</select></div></div>
                    </div>
                    <div class="grid-peca-medidas">
                        <div class="campo-medida"><label>Comprimento total (m)</label><input type="number" name="item_comprimento" min="0.0001" step="0.0001" placeholder="Ex.: 2,40" value="1.00" required><small class="medida-ajuda" role="status" aria-live="polite" hidden></small></div>
                        <div class="campo-medida"><label class="item-largura-label">Largura (m)</label><input type="number" name="item_largura" min="0.0001" step="0.0001" placeholder="Ex.: 0,60" value="1.00" required><small class="medida-ajuda" role="status" aria-live="polite" hidden></small></div>
                        <div><label>Detalhes da peça (opcional)</label><input type="text" name="item_observacao" placeholder="Ex.: Recorte para cuba"></div>
                    </div>
                    <div class="complementos">
                        <div class="acabamento-cabecalho">
                            <div class="titulo-secao-wrap">
                                <h4 class="titulo-complementos">Adicionais da peça (Saia, Frontão, Cuba, etc.)</h4>
                                <span class="resumo-secao-recolhida resumo-secao-comp" hidden></span>
                            </div>
                            <button type="button" class="btn-discreto btn-alternar-secao alternar-secao-comp" hidden>Recolher</button>
                        </div>
                        <div class="lista-complementos"></div>
                        <div class="btn-add-final-lista"><button type="button" class="secondary adicionar-complemento">+ Adicionar adicional</button></div>
                    </div>
                    <div class="acabamentos">
                        <div class="acabamento-cabecalho">
                            <div class="titulo-secao-wrap">
                                <h4 class="titulo-acabamentos">Acabamentos e serviços adicionais</h4>
                                <span class="resumo-secao-recolhida resumo-secao-acab" hidden></span>
                            </div>
                            <button type="button" class="btn-discreto btn-alternar-secao alternar-secao-acab" hidden>Recolher</button>
                        </div>
                        <div class="lista-acabamentos"></div>
                        <div class="btn-add-final-lista"><button type="button" class="secondary adicionar-acabamento">+ Adicionar acabamento</button></div>
                    </div>
                    <div class="item-calculo"><span class="area-item">Área: 1,00 m²</span><strong class="total-item">Total do item: R$ 0,00</strong></div>
                </div>
            </div>
        </template>
        <template id="complemento-template">
            <div class="complemento-linha">
                <div class="sub-cabecalho">
                    <div class="sub-titulo-wrap">
                        <strong class="sub-titulo">Adicional</strong>
                        <span class="sub-resumo"></span>
                    </div>
                    <div class="sub-cabecalho-acoes">
                        <button type="button" class="btn-discreto alternar-sub">Recolher</button>
                        <button type="button" class="warning remover-complemento" title="Remover adicional">X</button>
                    </div>
                </div>
                <div class="sub-corpo">
                    <div><label>Adicional cadastrado</label><div class="campo-select-busca"><input type="search" class="busca-select busca-adicional" placeholder="Pesquisar..."><select class="complemento-select">{adicionais_opcoes}</select></div></div>
                    <div class="lado-wrap">
                        <label class="complemento-desc-label">Lados / onde aplicar</label>
                        <select class="complemento-lado"></select>
                        <input type="text" class="complemento-descricao" placeholder="Ex.: pia, lateral...">
                    </div>
                    <div class="campo-medida"><label class="complemento-medida-label">Comprimento (m)</label><input type="number" class="complemento-comprimento" min="0.0001" step="0.0001" value="1.00" required><small class="formula-lado"></small><small class="medida-ajuda" role="status" aria-live="polite" hidden></small></div>
                    <div class="complemento-largura-wrap campo-medida"><label class="complemento-largura-label">Largura (m)</label><input type="number" class="complemento-largura" min="0.0001" step="0.0001" value="0.10"><small class="medida-ajuda" role="status" aria-live="polite" hidden></small></div>
                    <div><label>Subtotal por peça</label><input type="text" class="complemento-subtotal" value="R$ 0,00" readonly></div>
                </div>
            </div>
        </template>
        <template id="acabamento-template">
            <div class="acabamento-linha">
                <div class="sub-cabecalho">
                    <div class="sub-titulo-wrap">
                        <strong class="sub-titulo">Acabamento</strong>
                        <span class="sub-resumo"></span>
                    </div>
                    <div class="sub-cabecalho-acoes">
                        <button type="button" class="btn-discreto alternar-sub">Recolher</button>
                        <button type="button" class="warning remover-acabamento" title="Remover acabamento">X</button>
                    </div>
                </div>
                <div class="sub-corpo">
                    <div><label>Acabamento/serviço</label><div class="campo-select-busca"><input type="search" class="busca-select busca-acabamento" placeholder="Pesquisar..."><select class="acabamento-select" required>{acabamentos_opcoes}</select></div></div>
                    <div class="lado-wrap">
                        <label class="acabamento-desc-label">Lados / onde aplicar</label>
                        <select class="acabamento-lado"></select>
                        <input type="text" class="acabamento-descricao" placeholder="Ex.: central, recorte..." required>
                    </div>
                    <div class="campo-medida"><label class="acabamento-medida-label">Medida (m)</label><input type="number" class="acabamento-quantidade" min="0.0001" step="0.0001" value="1.00" required><small class="formula-lado"></small><small class="medida-ajuda" role="status" aria-live="polite" hidden></small></div>
                    <div class="acabamento-largura-wrap campo-medida" hidden><label class="acabamento-largura-label">Largura (m)</label><input type="number" class="acabamento-largura" min="0.0001" step="0.0001" value="1.00"><small class="medida-ajuda" role="status" aria-live="polite" hidden></small></div>
                    <div><label>Subtotal por peça</label><input type="text" class="acabamento-subtotal" value="R$ 0,00" readonly></div>
                    <input type="hidden" class="acabamento-aux-flag" value="0">
                    <div class="acabamento-extra" hidden><button type="button" class="secondary adicionar-sub-acabamento">+ Outro acabamento nesta peça</button></div>
                </div>
            </div>
        </template>
        <script>
            (() => {{
                const itens = document.getElementById('itens-orcamento');
                const modeloItem = document.getElementById('item-template');
                const modeloComplemento = document.getElementById('complemento-template');
                const modeloAcabamento = document.getElementById('acabamento-template');
                const chaveRascunhoLegado = 'orcamento-rascunho-v1';
                const chaveRascunho = `orcamento-rascunho-v2:${{vendedorAtualId}}:${{rascunhoIdInicial}}`;
                const formulario = document.getElementById('form-orcamento');
                let restaurandoRascunho = false;
                let timerAutosaveServidor = null;
                let rascunhoAlteradoPeloUsuario = false;
                let modoAgrupamento = 'lista';
                const gruposAmbienteRecolhidos = new Set();
                let ultimoTotalCalculado = 0;
                let acaoDesfazerAtual = null;
                let timerDesfazer = null;
                let envioLiberado = false;

                const statusAutosaveTopo = document.getElementById('status-autosave-topo');
                const statusAutosavePainel = document.getElementById('status-autosave');
                const atualizarStatusAutosave = (texto, offline = false, salvo = false) => {{
                    if (statusAutosaveTopo) {{
                        statusAutosaveTopo.textContent = texto;
                        statusAutosaveTopo.classList.toggle('offline', offline);
                        statusAutosaveTopo.classList.toggle('salvo', salvo);
                    }}
                    if (statusAutosavePainel) {{
                        statusAutosavePainel.textContent = texto;
                        statusAutosavePainel.classList.toggle('offline', offline);
                    }}
                }};
                const horaAtualCurta = () => new Date().toLocaleTimeString('pt-BR', {{ hour: '2-digit', minute: '2-digit' }});

                const toastDesfazer = document.getElementById('toast-desfazer');
                const toastDesfazerMsg = document.getElementById('toast-desfazer-msg');
                const fecharToastDesfazer = () => {{
                    if (timerDesfazer) clearTimeout(timerDesfazer);
                    timerDesfazer = null;
                    acaoDesfazerAtual = null;
                    if (toastDesfazer) toastDesfazer.hidden = true;
                }};
                const mostrarToastDesfazer = (mensagem, restaurarFn) => {{
                    if (timerDesfazer) clearTimeout(timerDesfazer);
                    acaoDesfazerAtual = restaurarFn;
                    if (toastDesfazerMsg) toastDesfazerMsg.textContent = mensagem;
                    if (toastDesfazer) toastDesfazer.hidden = false;
                    timerDesfazer = setTimeout(fecharToastDesfazer, 6500);
                }};
                document.getElementById('btn-desfazer-acao')?.addEventListener('click', () => {{
                    const fn = acaoDesfazerAtual;
                    fecharToastDesfazer();
                    if (fn) fn();
                }});
                document.getElementById('btn-fechar-toast')?.addEventListener('click', fecharToastDesfazer);

                const MODOS_LADO = [
                    {{ id: 'frente', label: 'Somente frente (1 comp.)', texto: 'Somente frente', c: 1, l: 0 }},
                    {{ id: 'frente_fundo', label: 'Frente e fundo (2 comp.)', texto: 'Frente e fundo', c: 2, l: 0 }},
                    {{ id: '1_lateral', label: '1 lateral (1 larg.)', texto: '1 lateral', c: 0, l: 1 }},
                    {{ id: '2_laterais', label: '2 laterais (2 larg.)', texto: '2 laterais', c: 0, l: 2 }},
                    {{ id: 'frente_1_lat', label: 'Frente e 1 lateral (comp. + larg.)', texto: 'Frente e 1 lateral', c: 1, l: 1 }},
                    {{ id: 'frente_2_lat', label: 'Frente e 2 laterais (comp. + 2 larg.)', texto: 'Frente e 2 laterais', c: 1, l: 2 }},
                    {{ id: '2_comp_1_larg', label: 'Frente, fundo e 1 lateral (2 comp. + larg.)', texto: 'Frente, fundo e 1 lateral', c: 2, l: 1 }},
                    {{ id: '4_lados', label: 'Todos os 4 lados (2 comp. + 2 larg.)', texto: 'Todos os 4 lados', c: 2, l: 2 }},
                    {{ id: 'manual', label: 'Medida manual (digitar)', texto: '', c: 0, l: 0 }},
                ];
                const preencherSelectLados = select => {{
                    select.innerHTML = MODOS_LADO.map(m => `<option value="${{m.id}}">${{m.label}}</option>`).join('');
                }};
                const formatarMoeda = valor => new Intl.NumberFormat('pt-BR', {{ style: 'currency', currency: 'BRL' }}).format(valor || 0);
                const formatarMedida = valor => Number(valor).toFixed(2).replace('.', ',');
                const formatarMedidaPrecisa = valor => new Intl.NumberFormat('pt-BR', {{ maximumFractionDigits: 4 }}).format(valor);
                const calcularLado = (ladoId, comp, larg) => {{
                    const modo = MODOS_LADO.find(m => m.id === ladoId);
                    if (!modo || modo.id === 'manual') return null;
                    const valor = Math.round((modo.c * comp + modo.l * larg) * 10000) / 10000;
                    const partes = [];
                    if (modo.c === 1) partes.push(formatarMedida(comp));
                    else if (modo.c > 1) partes.push(`${{formatarMedida(comp)}}×${{modo.c}}`);
                    if (modo.l === 1) partes.push(formatarMedida(larg));
                    else if (modo.l > 1) partes.push(`${{formatarMedida(larg)}}×${{modo.l}}`);
                    return {{ valor, texto: modo.texto, formula: partes.join(' + ') }};
                }};

                const alternarRecolhido = (item, recolher) => {{
                    const deveRecolher = recolher === undefined ? !item.classList.contains('recolhido') : recolher;
                    item.classList.toggle('recolhido', deveRecolher);
                    item.querySelector('.alternar-item').textContent = deveRecolher ? 'Editar' : 'Recolher';
                }};
                const alternarSubLinha = (linha, recolher) => {{
                    const deveRecolher = recolher === undefined ? !linha.classList.contains('recolhido') : recolher;
                    linha.classList.toggle('recolhido', deveRecolher);
                    const btn = linha.querySelector('.alternar-sub');
                    if (btn) btn.textContent = deveRecolher ? 'Editar' : 'Recolher';
                }};

                const atualizarAjudaMedida = (campo, mostrar = false, usarMetro = true) => {{
                    const ajuda = campo.parentElement.querySelector('.medida-ajuda');
                    if (!ajuda) return;
                    const metros = Number(campo.value);
                    const alertaAlto = !campo.readOnly && usarMetro && campo.value !== '' && Number.isFinite(metros) && metros >= 10;
                    if (alertaAlto) {{
                        const sugerido = Math.round((metros / 100) * 10000) / 10000;
                        const sugeridoTxt = formatarMedidaPrecisa(sugerido);
                        ajuda.hidden = false;
                        ajuda.classList.add('alerta-cm');
                        ajuda.innerHTML = '';
                        const span = document.createElement('span');
                        span.textContent = `${{formatarMedidaPrecisa(metros)}} m parece alto — quis dizer ${{sugeridoTxt}} m (${{formatarMedidaPrecisa(metros)}} cm)?`;
                        const btn = document.createElement('button');
                        btn.type = 'button';
                        btn.className = 'btn-corrigir-cm';
                        btn.textContent = `Usar ${{sugeridoTxt}} m`;
                        btn.addEventListener('mousedown', e => e.preventDefault());
                        btn.addEventListener('click', () => {{
                            campo.value = String(sugerido);
                            campo.dispatchEvent(new Event('input', {{ bubbles: true }}));
                            atualizarAjudaMedida(campo, true, true);
                        }});
                        ajuda.append(span, btn);
                        return;
                    }}
                    ajuda.classList.remove('alerta-cm');
                    if (campo.readOnly || !usarMetro || (!mostrar && document.activeElement !== campo)) {{ ajuda.hidden = true; return; }}
                    ajuda.hidden = false;
                    if (!campo.value || !Number.isFinite(metros) || metros <= 0) {{ ajuda.textContent = 'Digite a medida em metros (m).'; return; }}
                    let equivalencia = `${{formatarMedidaPrecisa(metros * 100)}} cm`;
                    if (metros < 0.01) equivalencia += ` (${{formatarMedidaPrecisa(metros * 1000)}} mm)`;
                    ajuda.textContent = `${{formatarMedidaPrecisa(metros)}} m = ${{equivalencia}}. Você está preenchendo em metros.`;
                }};

                const conectarAjudaMedida = (campo, usarMetro = () => true) => {{
                    campo.addEventListener('focus', () => atualizarAjudaMedida(campo, true, usarMetro()));
                    campo.addEventListener('input', () => atualizarAjudaMedida(campo, true, usarMetro()));
                    campo.addEventListener('blur', () => atualizarAjudaMedida(campo, false, usarMetro()));
                }};

                const coletarDadosItem = item => ({{
                    descricao: item.querySelector('[name="item_descricao"]').value,
                    ambiente: item.querySelector('[name="item_ambiente"]')?.value || '',
                    material_id: item.querySelector('[name="item_material_id"]').value,
                    comprimento: item.querySelector('[name="item_comprimento"]').value,
                    largura: item.querySelector('[name="item_largura"]').value,
                    observacao_item: item.querySelector('[name="item_observacao"]').value,
                    quantidade_pecas: item.querySelector('.qtd-valor').textContent,
                    complementos: [...item.querySelectorAll('.complemento-linha')].map(linha => ({{
                        adicional_id: linha.querySelector('.complemento-select').value,
                        lado: linha.querySelector('.complemento-lado').value,
                        descricao: linha.querySelector('.complemento-descricao').value,
                        medida: linha.querySelector('.complemento-comprimento').value,
                        largura: linha.querySelector('.complemento-largura').value
                    }})),
                    acabamentos: [...item.querySelectorAll('.acabamento-linha')].map(linha => ({{
                        acabamento_id: linha.querySelector('.acabamento-select').value,
                        lado: linha.querySelector('.acabamento-lado').value,
                        descricao: linha.querySelector('.acabamento-descricao').value,
                        medida: linha.querySelector('.acabamento-quantidade').value,
                        largura_m: linha.querySelector('.acabamento-largura').value,
                        auxiliar: linha.querySelector('.acabamento-aux-flag').value === '1'
                    }}))
                }});

                const montarRascunhoAtual = () => {{
                    const campo = nome => formulario.querySelector(`[name="${{nome}}"]`);
                    const selCliente = campo('cliente_id');
                    return {{
                        cliente_id: selCliente.value,
                        cliente_nome: selCliente.selectedOptions[0]?.value ? selCliente.selectedOptions[0].textContent.trim() : '',
                        busca_cliente: document.getElementById('busca-cliente').value,
                        forma_pagamento_id: campo('forma_pagamento_id').value,
                        entrada_valor: campo('entrada_valor').value,
                        prazo_entrega_dias: campo('prazo_entrega_dias').value,
                        desconto_percentual: campo('desconto_percentual').value,
                        gordura_percentual: campo('gordura_percentual').value,
                        observacoes: campo('observacoes').value,
                        orcamento_numero: campo('orcamento_numero')?.value || '',
                        total_estimado: ultimoTotalCalculado,
                        itens: [...itens.querySelectorAll('.item-orcamento')].map(coletarDadosItem)
                    }};
                }};

                const rascunhoTemConteudo = rasc => {{
                    if (!rasc) return false;
                    if (rasc.observacoes?.trim() || rasc.busca_cliente?.trim()) return true;
                    if ((rasc.itens || []).length > 1) return true;
                    return (rasc.itens || []).some(it => (it.descricao || '').trim() || (it.ambiente || '').trim() || (it.observacao_item || '').trim() || (it.complementos || []).length || (it.acabamentos || []).length);
                }};

                const enviarRascunhoServidor = (rascunho) => {{
                    if (envioLiberado || !rascunhoTemConteudo(rascunho)) return;
                    fetch('/salvar_rascunho_orcamento', {{
                        method: 'POST',
                        headers: {{ 'Content-Type': 'application/json' }},
                        body: JSON.stringify({{ id: rascunhoIdInicial, rascunho }})
                    }}).then(resp => {{
                        if (resp.ok) {{
                            atualizarStatusAutosave(`Salvo automaticamente às ${{horaAtualCurta()}} · privado`, false, true);
                        }} else {{
                            atualizarStatusAutosave('Salvo neste aparelho (falha ao sincronizar)', true, false);
                        }}
                    }}).catch(() => {{
                        atualizarStatusAutosave('Salvo neste aparelho (sem internet)', true, false);
                    }});
                }};

                const salvarRascunho = (dispararServidor = false) => {{
                    if (restaurandoRascunho) return;
                    const rascunho = montarRascunhoAtual();
                    try {{
                        localStorage.setItem(chaveRascunho, JSON.stringify(rascunho));
                        if (!dadosEdicao) localStorage.setItem(chaveRascunhoLegado, JSON.stringify(rascunho));
                    }} catch {{
                        try {{ sessionStorage.setItem(chaveRascunho, JSON.stringify(rascunho)); }} catch {{}}
                    }}
                    if (dispararServidor) rascunhoAlteradoPeloUsuario = true;
                    if (!rascunhoAlteradoPeloUsuario && !rascunhoServidor) return;
                    if (timerAutosaveServidor) clearTimeout(timerAutosaveServidor);
                    timerAutosaveServidor = setTimeout(() => enviarRascunhoServidor(montarRascunhoAtual()), 350);
                }};

                window.addEventListener('online', () => {{
                    if (rascunhoAlteradoPeloUsuario && !envioLiberado) {{
                        enviarRascunhoServidor(montarRascunhoAtual());
                    }}
                }});
                window.addEventListener('beforeunload', e => {{
                    if (!envioLiberado && rascunhoAlteradoPeloUsuario && rascunhoTemConteudo(montarRascunhoAtual())) {{
                        e.preventDefault();
                        e.returnValue = '';
                    }}
                }});

                const ligarBusca = (campo, select) => {{
                    campo.addEventListener('input', () => {{
                        const termo = campo.value.trim().toLowerCase();
                        [...select.options].forEach(opcao => {{ opcao.hidden = termo !== '' && !opcao.textContent.toLowerCase().includes(termo); }});
                        const visivel = [...select.options].find(opcao => !opcao.hidden);
                        if (visivel && (select.selectedOptions[0]?.hidden)) select.value = visivel.value;
                        select.dispatchEvent(new Event('change', {{ bubbles: true }}));
                    }});
                }};

                const atualizar = () => {{
                    let totalGeral = 0;
                    let totalComGordura = 0;
                    const gorduraPercentual = Math.max(0, Number(document.querySelector('[name="gordura_percentual"]').value) || 0);
                    [...itens.querySelectorAll('.item-orcamento')].forEach((item, indice) => {{
                        const nomeItem = item.querySelector('[name="item_descricao"]').value.trim();
                        item.querySelector('.item-titulo-wrap h3').textContent = nomeItem ? `Item ${{indice + 1}} · ${{nomeItem}}` : `Item ${{indice + 1}}`;

                        const spanQtd = item.querySelector('.qtd-valor');
                        const quantidadePecas = parseInt(spanQtd.textContent) || 1;
                        item.querySelector('.item-quantidade-pecas').value = quantidadePecas;

                        const comprimento = Number(item.querySelector('[name="item_comprimento"]').value) || 0;
                        const opcaoPrincipal = item.querySelector('[name="item_material_id"]').selectedOptions[0];
                        const principalCombinado = opcaoPrincipal?.dataset.unidade === 'm² + linear';
                        const campoLarguraItem = item.querySelector('[name="item_largura"]');
                        if (principalCombinado) {{
                            if (!campoLarguraItem.readOnly) campoLarguraItem.dataset.larguraAnterior = campoLarguraItem.value;
                            campoLarguraItem.value = opcaoPrincipal.dataset.largura || '';
                        }} else if (campoLarguraItem.readOnly) {{
                            campoLarguraItem.value = campoLarguraItem.dataset.larguraAnterior || '1.00';
                        }}
                        campoLarguraItem.readOnly = principalCombinado;
                        item.querySelector('.item-largura-label').textContent = principalCombinado ? 'Largura cadastrada (m)' : 'Largura (m)';
                        atualizarAjudaMedida(campoLarguraItem, false);
                        const largura = Number(campoLarguraItem.value) || 0;
                        const area = comprimento * largura;
                        const precoMaterial = Number(opcaoPrincipal?.dataset.preco) || 0;
                        const precoLinearPrincipal = principalCombinado ? Number(opcaoPrincipal.dataset.precoLinear) || 0 : 0;

                        item.querySelectorAll('.acabamento-linha').forEach(linha => {{
                            linha.querySelector('.acabamento-select').name = `acabamento_id_${{indice}}`;
                            linha.querySelector('.acabamento-lado').name = `acabamento_lado_${{indice}}`;
                            linha.querySelector('.acabamento-descricao').name = `acabamento_descricao_${{indice}}`;
                            linha.querySelector('.acabamento-quantidade').name = `acabamento_quantidade_${{indice}}`;
                            linha.querySelector('.acabamento-largura').name = `acabamento_largura_${{indice}}`;
                            linha.querySelector('.acabamento-aux-flag').name = `acabamento_aux_${{indice}}`;

                            const opcao = linha.querySelector('.acabamento-select').selectedOptions[0];
                            const preco = Number(opcao?.dataset.preco) || 0;
                            const precoLinear = Number(opcao?.dataset.precoLinear) || 0;
                            const unidade = opcao?.dataset.unidade || 'metro linear';
                            const combinado = unidade === 'm² + linear';
                            const acabamentoPorArea = unidade === 'm²';
                            const porUnidade = unidade === 'unidade';

                            const selLado = linha.querySelector('.acabamento-lado');
                            const campoDesc = linha.querySelector('.acabamento-descricao');
                            const campoMedida = linha.querySelector('.acabamento-quantidade');
                            const formulaEl = linha.querySelector('.formula-lado');

                            selLado.hidden = porUnidade;
                            if (porUnidade) {{
                                selLado.value = 'manual';
                            }}
                            const calc = porUnidade ? null : calcularLado(selLado.value, comprimento, largura);
                            if (calc) {{
                                campoDesc.hidden = true;
                                campoDesc.value = calc.texto;
                                campoMedida.value = calc.valor.toFixed(2);
                                campoMedida.readOnly = true;
                                campoMedida.classList.add('medida-auto');
                                formulaEl.textContent = calc.formula;
                                linha.querySelector('.acabamento-desc-label').textContent = 'Lados aplicados';
                            }} else {{
                                campoDesc.hidden = false;
                                if (MODOS_LADO.some(m => m.id !== 'manual' && m.texto === campoDesc.value)) campoDesc.value = '';
                                campoMedida.readOnly = false;
                                campoMedida.classList.remove('medida-auto');
                                formulaEl.textContent = '';
                                linha.querySelector('.acabamento-desc-label').textContent = porUnidade ? 'Descrição / local' : 'Lados / descrição manual';
                            }}

                            const medida = Number(campoMedida.value) || 0;
                            const campoLargura = linha.querySelector('.acabamento-largura');
                            const larguraAcabamento = combinado ? (Number(opcao?.dataset.largura) || 0) : (Number(campoLargura.value) || 0);
                            atualizarAjudaMedida(campoMedida, false, !porUnidade);
                            atualizarAjudaMedida(campoLargura, false, acabamentoPorArea);
                            linha.querySelector('.acabamento-medida-label').textContent = porUnidade ? 'Quantidade (un.)' : 'Comprimento (m)';
                            if (porUnidade) {{
                                campoMedida.step = '1';
                                campoMedida.min = '1';
                                if (campoMedida.value !== '') {{
                                    const inteiro = Math.max(1, Math.round(Number(campoMedida.value) || 1));
                                    if (Number(campoMedida.value) !== inteiro) campoMedida.value = inteiro;
                                }}
                            }} else {{
                                campoMedida.step = '0.0001';
                                campoMedida.min = '0.0001';
                            }}

                            linha.querySelector('.acabamento-largura-label').textContent = 'Largura (m)';
                            linha.querySelector('.acabamento-largura-wrap').hidden = !acabamentoPorArea;
                            linha.classList.toggle('com-largura', acabamentoPorArea);
                            linha.querySelector('.acabamento-largura').required = acabamentoPorArea;

                            const areaAcabamento = medida * larguraAcabamento;
                            const subtotal = combinado ? areaAcabamento * preco + medida * precoLinear : acabamentoPorArea ? areaAcabamento * preco : medida * preco;
                            linha.querySelector('.acabamento-subtotal').title = combinado ? `${{medida.toFixed(2)}} m x ${{larguraAcabamento.toFixed(2)}} m = ${{areaAcabamento.toFixed(2)}} m²` : '';
                            linha.querySelector('.acabamento-subtotal').value = formatarMoeda(subtotal);
                            linha.dataset.quantidadeResumo = combinado
                                ? `${{formatarMedida(areaAcabamento)}} m² x ${{quantidadePecas}} = ${{formatarMedida(areaAcabamento * quantidadePecas)}} m²; ${{formatarMedida(medida)}} m x ${{quantidadePecas}} = ${{formatarMedida(medida * quantidadePecas)}} m`
                                : acabamentoPorArea
                                    ? `${{formatarMedida(areaAcabamento)}} m² x ${{quantidadePecas}} = ${{formatarMedida(areaAcabamento * quantidadePecas)}} m²`
                                    : porUnidade
                                        ? `${{formatarMedida(medida)}} un. x ${{quantidadePecas}} = ${{formatarMedida(medida * quantidadePecas)}} un.`
                                        : `${{formatarMedida(medida)}} m x ${{quantidadePecas}} = ${{formatarMedida(medida * quantidadePecas)}} m`;
                            linha.dataset.subtotal = subtotal;
                            const rotuloResumo = campoDesc.value.trim() || (opcao?.textContent || 'Acabamento').split(' - ')[0];
                            linha.dataset.quantidadeResumo = `${{rotuloResumo}}: ${{linha.dataset.quantidadeResumo}}`;
                            linha.querySelector('.acabamento-extra').hidden = opcao?.dataset.auxiliar !== '1';
                            const subTitAcab = linha.querySelector('.sub-titulo');
                            const subResAcab = linha.querySelector('.sub-resumo');
                            if (subTitAcab) {{
                                const nomeAcabCurto = (opcao?.textContent || 'Acabamento').split(' - ')[0];
                                const idxAcabLinha = [...item.querySelectorAll('.acabamento-linha')].indexOf(linha) + 1;
                                subTitAcab.textContent = `${{idxAcabLinha}}. ${{nomeAcabCurto}}${{linha.classList.contains('acabamento-aux') ? ' (auxiliar)' : ''}}`;
                            }}
                            if (subResAcab) {{
                                const partesAcab = [];
                                if (campoDesc.value.trim()) partesAcab.push(campoDesc.value.trim());
                                partesAcab.push(porUnidade ? `${{formatarMedidaPrecisa(medida)}} un.` : acabamentoPorArea ? `${{formatarMedida(medida)}}×${{formatarMedida(larguraAcabamento)}} m` : `${{formatarMedida(medida)}} m`);
                                subResAcab.innerHTML = `${{partesAcab.join(' · ')}} · <strong>${{formatarMoeda(subtotal)}}</strong>`;
                            }}
                        }});

                        let somaComplementos = 0;
                        const resumoComplementos = [];
                        item.querySelectorAll('.complemento-linha').forEach(linha => {{
                            linha.querySelector('.complemento-select').name = `complemento_id_${{indice}}`;
                            linha.querySelector('.complemento-lado').name = `complemento_lado_${{indice}}`;
                            linha.querySelector('.complemento-descricao').name = `complemento_descricao_${{indice}}`;
                            linha.querySelector('.complemento-comprimento').name = `complemento_comprimento_${{indice}}`;
                            linha.querySelector('.complemento-largura').name = `complemento_largura_${{indice}}`;

                            const opcao = linha.querySelector('.complemento-select').selectedOptions[0];
                            const unidade = opcao?.dataset.unidade || 'm²';
                            const base = opcao?.dataset.base || '';
                            const precoCadastrado = Number(opcao?.dataset.preco) || 0;
                            const precoLinear = Number(opcao?.dataset.precoLinear) || 0;
                            const combinado = unidade === 'm² + linear';
                            const porArea = unidade === 'm²' || combinado;
                            const porUnidade = unidade === 'unidade';

                            const selLado = linha.querySelector('.complemento-lado');
                            const campoDesc = linha.querySelector('.complemento-descricao');
                            const campoMedida = linha.querySelector('.complemento-comprimento');
                            const formulaEl = linha.querySelector('.formula-lado');
                            const isPersonalizado = !linha.querySelector('.complemento-select').value;

                            selLado.hidden = porUnidade;
                            if (porUnidade) {{
                                selLado.value = 'manual';
                            }}
                            const calc = porUnidade ? null : calcularLado(selLado.value, comprimento, largura);
                            if (calc) {{
                                campoDesc.hidden = isPersonalizado ? false : true;
                                if (!isPersonalizado) campoDesc.value = calc.texto;
                                campoMedida.value = calc.valor.toFixed(2);
                                campoMedida.readOnly = true;
                                campoMedida.classList.add('medida-auto');
                                formulaEl.textContent = calc.formula;
                                linha.querySelector('.complemento-desc-label').textContent = isPersonalizado ? 'Nome do adicional' : 'Lados aplicados';
                            }} else {{
                                campoDesc.hidden = false;
                                if (!isPersonalizado && MODOS_LADO.some(m => m.id !== 'manual' && m.texto === campoDesc.value)) campoDesc.value = '';
                                campoMedida.readOnly = false;
                                campoMedida.classList.remove('medida-auto');
                                formulaEl.textContent = '';
                                linha.querySelector('.complemento-desc-label').textContent = isPersonalizado ? 'Nome do adicional' : (porUnidade ? 'Local / detalhe (opcional)' : 'Lados / detalhe manual');
                            }}

                            campoDesc.required = isPersonalizado;
                            campoDesc.placeholder = isPersonalizado ? 'Ex.: Saia ou Frontão' : 'Ex.: pia, lateral...';

                            const medida = Number(campoMedida.value) || 0;
                            const wrapLargura = linha.querySelector('.complemento-largura-wrap');
                            const campoLargura = linha.querySelector('.complemento-largura');
                            if (combinado) {{
                                if (!campoLargura.readOnly) campoLargura.dataset.larguraAnterior = campoLargura.value;
                                campoLargura.value = opcao?.dataset.largura || '';
                            }} else if (campoLargura.readOnly) {{
                                campoLargura.value = campoLargura.dataset.larguraAnterior || '0.10';
                            }}
                            campoLargura.readOnly = combinado;
                            wrapLargura.hidden = !porArea;
                            linha.classList.toggle('com-largura', porArea);
                            campoLargura.required = porArea;

                            linha.querySelector('.complemento-medida-label').textContent = porUnidade ? 'Quantidade (un.)' : 'Comprimento (m)';
                            if (porUnidade) {{
                                campoMedida.step = '1';
                                campoMedida.min = '1';
                                if (campoMedida.value !== '') {{
                                    const inteiro = Math.max(1, Math.round(Number(campoMedida.value) || 1));
                                    if (Number(campoMedida.value) !== inteiro) campoMedida.value = inteiro;
                                }}
                            }} else {{
                                campoMedida.step = '0.0001';
                                campoMedida.min = '0.0001';
                            }}

                            linha.querySelector('.complemento-largura-label').textContent = combinado ? 'Largura cadastrada (m)' : 'Largura (m)';
                            atualizarAjudaMedida(campoMedida, false, !porUnidade);
                            atualizarAjudaMedida(campoLargura, false, porArea);

                            const largC = Number(campoLargura.value) || 0;
                            const areaC = porArea ? medida * largC : 0;
                            const precoM2 = base === '__peca__' ? precoMaterial : precoCadastrado;

                            let subC = 0;
                            if (porUnidade || unidade === 'metro linear') {{
                                subC = medida * precoCadastrado;
                            }} else if (combinado) {{
                                subC = areaC * precoM2 + medida * precoLinear;
                            }} else {{
                                subC = areaC * precoM2;
                            }}

                            linha.querySelector('.complemento-subtotal').value = formatarMoeda(subC);
                            somaComplementos += subC;

                            const nomeBase = isPersonalizado ? '' : (opcao?.textContent || '').split(' - ')[0];
                            const descTexto = campoDesc.value.trim();
                            const nomeC = descTexto || nomeBase || 'Adicional';
                            if (porUnidade) {{
                                resumoComplementos.push(`${{nomeC}}: ${{formatarMedidaPrecisa(medida * quantidadePecas)}} un.`);
                            }} else if (unidade === 'metro linear') {{
                                resumoComplementos.push(`${{nomeC}}: ${{formatarMedida(medida * quantidadePecas)}} m`);
                            }} else {{
                                resumoComplementos.push(`${{nomeC}}: ${{formatarMedida(areaC * quantidadePecas)}} m²`);
                            }}
                            const subTitComp = linha.querySelector('.sub-titulo');
                            const subResComp = linha.querySelector('.sub-resumo');
                            if (subTitComp) {{
                                const idxCompLinha = [...item.querySelectorAll('.complemento-linha')].indexOf(linha) + 1;
                                subTitComp.textContent = `${{idxCompLinha}}. ${{nomeBase || descTexto || 'Adicional personalizado'}}`;
                            }}
                            if (subResComp) {{
                                const partesComp = [];
                                if (nomeBase && descTexto) partesComp.push(descTexto);
                                partesComp.push(porUnidade ? `${{formatarMedidaPrecisa(medida)}} un.` : porArea ? `${{formatarMedida(medida)}}×${{formatarMedida(largC)}} m` : `${{formatarMedida(medida)}} m`);
                                subResComp.innerHTML = `${{partesComp.join(' · ')}} · <strong>${{formatarMoeda(subC)}}</strong>`;
                            }}
                        }});

                        const qtdComp = item.querySelectorAll('.complemento-linha').length;
                        const qtdAcab = item.querySelectorAll('.acabamento-linha').length;
                        item.querySelector('.titulo-complementos').textContent = qtdComp ? `Adicionais da peça (${{qtdComp}})` : 'Adicionais da peça (Saia, Frontão, Cuba, etc.)';
                        item.querySelector('.titulo-acabamentos').textContent = qtdAcab ? `Acabamentos e serviços adicionais (${{qtdAcab}})` : 'Acabamentos e serviços adicionais';
                        const btnSecComp = item.querySelector('.alternar-secao-comp');
                        const resSecComp = item.querySelector('.resumo-secao-comp');
                        const secCompEl = item.querySelector('.complementos');
                        if (btnSecComp) {{
                            btnSecComp.hidden = qtdComp === 0;
                            btnSecComp.textContent = secCompEl?.classList.contains('secao-recolhida') ? 'Expandir' : 'Recolher';
                        }}
                        if (resSecComp) {{
                            resSecComp.hidden = !(qtdComp > 0 && secCompEl?.classList.contains('secao-recolhida'));
                            resSecComp.textContent = `· ${{formatarMoeda(somaComplementos)}}/pç`;
                        }}
                        const btnSecAcab = item.querySelector('.alternar-secao-acab');
                        const resSecAcab = item.querySelector('.resumo-secao-acab');
                        const secAcabEl = item.querySelector('.acabamentos');
                        const somaAcabSec = [...item.querySelectorAll('.acabamento-linha')].reduce((s, l) => s + Number(l.dataset.subtotal || 0), 0);
                        if (btnSecAcab) {{
                            btnSecAcab.hidden = qtdAcab === 0;
                            btnSecAcab.textContent = secAcabEl?.classList.contains('secao-recolhida') ? 'Expandir' : 'Recolher';
                        }}
                        if (resSecAcab) {{
                            resSecAcab.hidden = !(qtdAcab > 0 && secAcabEl?.classList.contains('secao-recolhida'));
                            resSecAcab.textContent = `· ${{formatarMoeda(somaAcabSec)}}/pç`;
                        }}
                        const btnAdic = item.querySelector('.adicionar-complemento');
                        if (btnAdic) btnAdic.textContent = qtdComp ? `+ Adicionar adicional (${{qtdComp + 1}}º)` : '+ Adicionar adicional';
                        const btnAcab = item.querySelector('.adicionar-acabamento');
                        if (btnAcab) btnAcab.textContent = qtdAcab ? `+ Adicionar acabamento (${{qtdAcab + 1}}º)` : '+ Adicionar acabamento';

                        const totalAcabamentos = [...item.querySelectorAll('.acabamento-linha')].reduce((soma, linha) => soma + Number(linha.dataset.subtotal || 0), 0);
                        const totalItem = (area * precoMaterial + comprimento * precoLinearPrincipal + somaComplementos + totalAcabamentos) * quantidadePecas;
                        const quantidadesAcabamento = [...item.querySelectorAll('.acabamento-linha')].map(linha => linha.dataset.quantidadeResumo).filter(Boolean);
                        const nomeResumo = nomeItem || `Item ${{indice + 1}}`;
                        const resumoPrincipal = [`${{nomeResumo}}: ${{formatarMedida(area)}} m² x ${{quantidadePecas}} = ${{formatarMedida(area * quantidadePecas)}} m²`];
                        if (principalCombinado) resumoPrincipal.push(`Linear: ${{formatarMedida(comprimento)}} m x ${{quantidadePecas}} = ${{formatarMedida(comprimento * quantidadePecas)}} m`);
                        item.querySelector('.area-item').textContent = [...resumoPrincipal, ...resumoComplementos, ...quantidadesAcabamento].join(' | ');
                        item.querySelector('.total-item').textContent = `Total do item: ${{formatarMoeda(totalItem)}}`;

                        const ambienteItem = (item.querySelector('[name="item_ambiente"]')?.value || '').trim();
                        item.dataset.valorItem = String(totalItem);
                        item.dataset.ambienteItem = ambienteItem;
                        const nomeMaterialCurto = (opcaoPrincipal?.textContent || '').split(' - ')[0] || 'Sem material';
                        const partesBarra = [`${{quantidadePecas}}x`, nomeMaterialCurto, `${{formatarMedida(comprimento)}}×${{formatarMedida(largura)}} m`];
                        if (qtdComp) partesBarra.push(`${{qtdComp}} adic.`);
                        if (qtdAcab) partesBarra.push(`${{qtdAcab}} acab.`);
                        const badgeAmb = ambienteItem ? `<span class="item-ambiente-badge">${{ambienteItem.replace(/[&<>"']/g, ch => ({{'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}}[ch]))}}</span>` : '';
                        item.querySelector('.item-resumo-barra').innerHTML = `${{badgeAmb}}${{partesBarra.join(' · ')}} · <strong>${{formatarMoeda(totalItem)}}</strong>`;

                        totalGeral += totalItem;
                        totalComGordura += Math.round(totalItem * (1 + gorduraPercentual / 100) * 100) / 100;
                    }});
                    const descontoPercentual = Math.max(0, Math.min(100, Number(document.querySelector('[name="desconto_percentual"]').value) || 0));
                    const subtotalComGordura = totalComGordura;
                    const valorDesconto = subtotalComGordura * descontoPercentual / 100;
                    const totalFinal = subtotalComGordura - valorDesconto;
                    ultimoTotalCalculado = Math.round(totalFinal * 100) / 100;
                    document.getElementById('subtotal-orcamento').textContent = formatarMoeda(subtotalComGordura);
                    document.getElementById('valor-desconto').textContent = formatarMoeda(valorDesconto);
                    document.getElementById('total-orcamento').textContent = formatarMoeda(totalFinal);
                    const entrada = Math.max(0, Math.min(totalFinal, Number(document.querySelector('[name="entrada_valor"]').value) || 0));
                    document.getElementById('entrada-prevista').textContent = formatarMoeda(entrada);
                    document.getElementById('saldo-entrega').textContent = formatarMoeda(totalFinal - entrada);
                    const totalPecas = itens.querySelectorAll('.item-orcamento').length;
                    const btnRodapePeca = document.getElementById('adicionar-item-rodape');
                    if (btnRodapePeca) btnRodapePeca.textContent = totalPecas ? `+ Adicionar peça (${{totalPecas + 1}}ª peça)` : '+ Adicionar primeira peça';
                    const barraQtd = document.getElementById('barra-qtd-pecas');
                    if (barraQtd) barraQtd.textContent = `${{totalPecas}} ${{totalPecas === 1 ? 'peça' : 'peças'}}`;
                    const barraTot = document.getElementById('barra-total-orcamento');
                    if (barraTot) barraTot.textContent = formatarMoeda(totalFinal);
                    const valTot = document.getElementById('validacao-total');
                    if (valTot) valTot.textContent = formatarMoeda(totalFinal);
                    if (typeof renderizarAgrupamentoAmbiente === 'function') renderizarAgrupamentoAmbiente();
                    salvarRascunho(false);
                    if (typeof aplicarFiltroPecas === 'function') aplicarFiltroPecas();
                }};

                const adicionarItem = (dadosItem = null, recolherAnteriores = true) => {{
                    const ultimoItemExistente = !dadosItem && !restaurandoRascunho ? [...itens.querySelectorAll('.item-orcamento')].at(-1) : null;
                    const ultimaPedra = ultimoItemExistente?.querySelector('[name="item_material_id"]')?.value || '';
                    const ultimoAmbiente = ultimoItemExistente?.querySelector('[name="item_ambiente"]')?.value || '';
                    if (recolherAnteriores) {{
                        itens.querySelectorAll('.item-orcamento').forEach(outro => alternarRecolhido(outro, true));
                    }}
                    const fragmento = modeloItem.content.cloneNode(true);
                    const item = fragmento.querySelector('.item-orcamento');

                    item.querySelector('.remover-item').addEventListener('click', e => {{
                        e.stopPropagation();
                        const todosItens = [...itens.querySelectorAll('.item-orcamento')];
                        const indiceOriginal = todosItens.indexOf(item);
                        const snapshot = coletarDadosItem(item);
                        const nomeSnap = (snapshot.descricao || '').trim() || `Item ${{indiceOriginal + 1}}`;
                        item.remove();
                        rascunhoAlteradoPeloUsuario = true;
                        atualizar();
                        salvarRascunho(true);
                        mostrarToastDesfazer(`"${{nomeSnap}}" removida.`, () => {{
                            const atuais = [...itens.querySelectorAll('.item-orcamento')];
                            const restaurado = adicionarItem(snapshot, false);
                            const ref = atuais[indiceOriginal];
                            if (ref) itens.insertBefore(restaurado, ref);
                            alternarRecolhido(restaurado, false);
                            atualizar();
                            salvarRascunho(true);
                            restaurado.scrollIntoView({{ behavior: 'smooth', block: 'center' }});
                        }});
                    }});
                    item.querySelector('.duplicar-item').addEventListener('click', e => {{
                        e.stopPropagation();
                        const baseDados = coletarDadosItem(item);
                        const copiaDados = {{
                            ...baseDados,
                            descricao: baseDados.descricao.trim() ? `${{baseDados.descricao.trim()}} (cópia)` : '',
                            quantidade_pecas: parseInt(item.querySelector('.qtd-valor').textContent) || 1,
                        }};
                        const campoBuscaPecas = document.getElementById('busca-pecas');
                        if (campoBuscaPecas && campoBuscaPecas.value) campoBuscaPecas.value = '';
                        const novoItem = adicionarItem(copiaDados, true);
                        item.after(novoItem);
                        alternarRecolhido(novoItem, false);
                        rascunhoAlteradoPeloUsuario = true;
                        atualizar();
                        salvarRascunho(true);
                        novoItem.scrollIntoView({{ behavior: 'smooth', block: 'center' }});
                        setTimeout(() => novoItem.querySelector('[name="item_descricao"]')?.focus({{ preventScroll: true }}), 80);
                    }});
                    item.querySelector('.alternar-item').addEventListener('click', e => {{
                        e.stopPropagation();
                        const vaiAbrir = item.classList.contains('recolhido');
                        if (vaiAbrir) {{
                            itens.querySelectorAll('.item-orcamento').forEach(outro => {{ if (outro !== item) alternarRecolhido(outro, true); }});
                        }}
                        alternarRecolhido(item, !vaiAbrir);
                    }});
                    item.querySelector('.item-cabecalho').addEventListener('click', e => {{
                        if (e.target.closest('button')) return;
                        const vaiAbrir = item.classList.contains('recolhido');
                        if (vaiAbrir) {{
                            itens.querySelectorAll('.item-orcamento').forEach(outro => {{ if (outro !== item) alternarRecolhido(outro, true); }});
                        }}
                        alternarRecolhido(item, !vaiAbrir);
                    }});

                    const spanQtd = item.querySelector('.qtd-valor');
                    item.querySelector('.qtd-mais').addEventListener('click', e => {{
                        e.stopPropagation();
                        spanQtd.textContent = (parseInt(spanQtd.textContent) || 1) + 1;
                        atualizar();
                    }});
                    item.querySelector('.qtd-menos').addEventListener('click', e => {{
                        e.stopPropagation();
                        const qtd = parseInt(spanQtd.textContent) || 1;
                        if (qtd > 1) {{
                            spanQtd.textContent = qtd - 1;
                            atualizar();
                        }}
                    }});

                    ligarBusca(item.querySelector('.busca-material'), item.querySelector('[name="item_material_id"]'));

                    const criarComplemento = (dadosComp = null) => {{
                        const comp = modeloComplemento.content.cloneNode(true).querySelector('.complemento-linha');
                        const selLado = comp.querySelector('.complemento-lado');
                        preencherSelectLados(selLado);
                        conectarAjudaMedida(comp.querySelector('.complemento-comprimento'), () => comp.querySelector('.complemento-select').selectedOptions[0]?.dataset.unidade !== 'unidade');
                        conectarAjudaMedida(comp.querySelector('.complemento-largura'));
                        ligarBusca(comp.querySelector('.busca-adicional'), comp.querySelector('.complemento-select'));
                        comp.querySelector('.alternar-sub')?.addEventListener('click', e => {{ e.stopPropagation(); alternarSubLinha(comp); }});
                        comp.querySelector('.sub-cabecalho')?.addEventListener('click', e => {{ if (e.target.closest('button')) return; alternarSubLinha(comp); }});
                        comp.querySelector('.remover-complemento').addEventListener('click', () => {{
                            const listaComp = item.querySelector('.lista-complementos');
                            const idxComp = [...listaComp.querySelectorAll('.complemento-linha')].indexOf(comp);
                            const snapComp = {{
                                adicional_id: comp.querySelector('.complemento-select').value,
                                lado: comp.querySelector('.complemento-lado').value,
                                descricao: comp.querySelector('.complemento-descricao').value,
                                medida: comp.querySelector('.complemento-comprimento').value,
                                largura: comp.querySelector('.complemento-largura').value,
                            }};
                            comp.remove();
                            rascunhoAlteradoPeloUsuario = true;
                            atualizar();
                            salvarRascunho(true);
                            mostrarToastDesfazer('Adicional removido.', () => {{
                                const ref = [...listaComp.querySelectorAll('.complemento-linha')][idxComp];
                                const novoComp = criarComplemento(snapComp);
                                if (ref) listaComp.insertBefore(novoComp, ref);
                                atualizar();
                                salvarRascunho(true);
                            }});
                        }});
                        comp.addEventListener('input', atualizar);
                        comp.addEventListener('change', atualizar);
                        if (dadosComp) {{
                            const sel = comp.querySelector('.complemento-select');
                            if (dadosComp.adicional_id) {{
                                sel.value = dadosComp.adicional_id;
                                comp.querySelector('.complemento-descricao').value = dadosComp.descricao || '';
                            }} else {{
                                sel.value = '';
                                comp.querySelector('.complemento-descricao').value = dadosComp.descricao || dadosComp.nome || '';
                            }}
                            selLado.value = dadosComp.lado || 'manual';
                            comp.querySelector('.complemento-comprimento').value = dadosComp.medida ?? dadosComp.comprimento ?? 1;
                            comp.querySelector('.complemento-largura').value = dadosComp.largura ?? 0.10;
                        }}
                        item.querySelector('.lista-complementos').append(comp);
                        atualizar();
                        return comp;
                    }};
                    item.querySelector('.alternar-secao-comp')?.addEventListener('click', () => {{
                        item.querySelector('.complementos')?.classList.toggle('secao-recolhida');
                        atualizar();
                    }});
                    item.querySelector('.alternar-secao-acab')?.addEventListener('click', () => {{
                        item.querySelector('.acabamentos')?.classList.toggle('secao-recolhida');
                        atualizar();
                    }});
                    item.querySelector('.adicionar-complemento').addEventListener('click', () => {{
                        item.querySelector('.complementos')?.classList.remove('secao-recolhida');
                        criarComplemento(null);
                    }});

                    const criarAcabamento = (origem, dadosAcabamento = null) => {{
                        const acabamento = modeloAcabamento.content.cloneNode(true).querySelector('.acabamento-linha');
                        const selLado = acabamento.querySelector('.acabamento-lado');
                        preencherSelectLados(selLado);
                        conectarAjudaMedida(acabamento.querySelector('.acabamento-quantidade'), () => acabamento.querySelector('.acabamento-select').selectedOptions[0]?.dataset.unidade !== 'unidade');
                        conectarAjudaMedida(acabamento.querySelector('.acabamento-largura'), () => acabamento.querySelector('.acabamento-select').selectedOptions[0]?.dataset.unidade === 'm²');
                        acabamento.querySelector('.remover-acabamento').addEventListener('click', () => {{
                            const listaAcab = item.querySelector('.lista-acabamentos');
                            const idxAcab = [...listaAcab.querySelectorAll('.acabamento-linha')].indexOf(acabamento);
                            const snapAcab = {{
                                acabamento_id: acabamento.querySelector('.acabamento-select').value,
                                lado: acabamento.querySelector('.acabamento-lado').value,
                                descricao: acabamento.querySelector('.acabamento-descricao').value,
                                medida: acabamento.querySelector('.acabamento-quantidade').value,
                                largura_m: acabamento.querySelector('.acabamento-largura').value,
                                auxiliar: acabamento.querySelector('.acabamento-aux-flag').value === '1',
                            }};
                            acabamento.remove();
                            rascunhoAlteradoPeloUsuario = true;
                            atualizar();
                            salvarRascunho(true);
                            mostrarToastDesfazer('Acabamento removido.', () => {{
                                const ref = [...listaAcab.querySelectorAll('.acabamento-linha')][idxAcab];
                                const novoAcab = criarAcabamento(null, snapAcab);
                                if (ref) listaAcab.insertBefore(novoAcab, ref);
                                atualizar();
                                salvarRascunho(true);
                            }});
                        }});
                        ligarBusca(acabamento.querySelector('.busca-acabamento'), acabamento.querySelector('.acabamento-select'));
                        acabamento.querySelector('.alternar-sub')?.addEventListener('click', e => {{ e.stopPropagation(); alternarSubLinha(acabamento); }});
                        acabamento.querySelector('.sub-cabecalho')?.addEventListener('click', e => {{ if (e.target.closest('button')) return; alternarSubLinha(acabamento); }});
                        acabamento.querySelector('.adicionar-sub-acabamento').addEventListener('click', () => criarAcabamento(acabamento));
                        acabamento.addEventListener('input', atualizar);
                        acabamento.addEventListener('change', atualizar);
                        if (dadosAcabamento) {{
                            acabamento.querySelector('.acabamento-select').value = dadosAcabamento.acabamento_id || '';
                            selLado.value = dadosAcabamento.lado || MODOS_LADO.find(m => m.texto && m.texto === dadosAcabamento.descricao)?.id || 'manual';
                            acabamento.querySelector('.acabamento-descricao').value = dadosAcabamento.descricao || '';
                            acabamento.querySelector('.acabamento-quantidade').value = dadosAcabamento.medida ?? dadosAcabamento.quantidade ?? 1;
                            acabamento.querySelector('.acabamento-largura').value = dadosAcabamento.largura_m ?? 1;
                            acabamento.querySelector('.acabamento-aux-flag').value = dadosAcabamento.auxiliar ? '1' : '0';
                            if (dadosAcabamento.auxiliar && origem) {{
                                acabamento.classList.add('acabamento-aux');
                                const titulo = document.createElement('div');
                                titulo.className = 'aux-titulo';
                                titulo.textContent = `Acabamento auxiliar de: ${{origem.querySelector('.acabamento-select').selectedOptions[0]?.textContent.split(' - ')[0] || 'acabamento acima'}}`;
                                acabamento.prepend(titulo);
                            }}
                            origem ? origem.after(acabamento) : item.querySelector('.lista-acabamentos').append(acabamento);
                        }} else if (origem) {{
                            const select = acabamento.querySelector('.acabamento-select');
                            const simples = [...select.options].find(opcao => opcao.dataset.unidade !== 'm² + linear');
                            if (simples) select.value = simples.value;
                            selLado.value = origem.querySelector('.acabamento-lado').value;
                            acabamento.querySelector('.acabamento-descricao').value = origem.querySelector('.acabamento-descricao').value;
                            acabamento.querySelector('.acabamento-quantidade').value = origem.querySelector('.acabamento-quantidade').value;
                            acabamento.style.marginLeft = '';
                            acabamento.classList.add('acabamento-aux');
                            acabamento.querySelector('.acabamento-aux-flag').value = '1';
                            const titulo = document.createElement('div');
                            titulo.className = 'aux-titulo';
                            titulo.textContent = `Acabamento auxiliar de: ${{origem.querySelector('.acabamento-select').selectedOptions[0]?.textContent.split(' - ')[0] || 'acabamento acima'}}`;
                            acabamento.prepend(titulo);
                            origem.after(acabamento);
                        }} else {{
                            item.querySelector('.lista-acabamentos').append(acabamento);
                        }}
                        atualizar();
                        return acabamento;
                    }};
                    item.querySelector('.adicionar-acabamento').addEventListener('click', () => {{
                        item.querySelector('.acabamentos')?.classList.remove('secao-recolhida');
                        criarAcabamento(null);
                    }});
                    conectarAjudaMedida(item.querySelector('[name="item_comprimento"]'));
                    conectarAjudaMedida(item.querySelector('[name="item_largura"]'));
                    item.addEventListener('input', atualizar);
                    item.addEventListener('change', atualizar);
                    itens.append(item);
                    if (dadosItem) {{
                        item.querySelector('[name="item_descricao"]').value = dadosItem.descricao || '';
                        if (item.querySelector('[name="item_ambiente"]')) item.querySelector('[name="item_ambiente"]').value = dadosItem.ambiente || '';
                        item.querySelector('[name="item_material_id"]').value = dadosItem.material_id || '';
                        item.querySelector('[name="item_comprimento"]').value = dadosItem.comprimento || 1;
                        item.querySelector('[name="item_largura"]').value = dadosItem.largura || 1;
                        item.querySelector('.qtd-valor').textContent = dadosItem.quantidade_pecas || 1;
                        if (dadosItem.observacao_item) item.querySelector('[name="item_observacao"]').value = dadosItem.observacao_item;
                        (dadosItem.complementos || []).forEach(criarComplemento);
                        let acabamentoPrincipal = null;
                        (dadosItem.acabamentos || []).forEach(dadosAcabamento => {{
                            const origem = dadosAcabamento.auxiliar ? acabamentoPrincipal : null;
                            const linha = criarAcabamento(origem, dadosAcabamento);
                            if (!dadosAcabamento.auxiliar) acabamentoPrincipal = linha;
                        }});
                    }} else {{
                        if (ultimaPedra) item.querySelector('[name="item_material_id"]').value = ultimaPedra;
                        if (ultimoAmbiente && item.querySelector('[name="item_ambiente"]')) item.querySelector('[name="item_ambiente"]').value = ultimoAmbiente;
                    }}
                    atualizar();
                    if (!restaurandoRascunho && !dadosItem) {{
                        item.scrollIntoView({{ behavior: 'smooth', block: 'center' }});
                        setTimeout(() => item.querySelector('[name="item_descricao"]')?.focus({{ preventScroll: true }}), 80);
                    }}
                    return item;
                }};

                const normalizarTexto = txt => String(txt || '').normalize('NFD').replace(/[\u0300-\u036f]/g, '').toLocaleLowerCase('pt-BR');
                const campoBuscaPecas = document.getElementById('busca-pecas');
                const btnLimparBuscaPecas = document.getElementById('limpar-busca-pecas');
                const infoBuscaPecas = document.getElementById('busca-pecas-info');
                const vazioBuscaPecas = document.getElementById('busca-pecas-vazio');
                const aplicarFiltroPecas = () => {{
                    if (!campoBuscaPecas) return;
                    const termo = normalizarTexto(campoBuscaPecas.value.trim());
                    const todos = [...itens.querySelectorAll('.item-orcamento')];
                    let visiveis = 0;
                    todos.forEach((it, idx) => {{
                        if (!termo) {{
                            it.classList.remove('filtrado-fora');
                            visiveis++;
                            return;
                        }}
                        const partes = [
                            `item ${{idx + 1}}`,
                            String(idx + 1),
                            it.querySelector('[name="item_descricao"]')?.value,
                            it.querySelector('[name="item_ambiente"]')?.value,
                            it.querySelector('[name="item_material_id"]')?.selectedOptions[0]?.textContent,
                            it.querySelector('[name="item_observacao"]')?.value,
                            ...[...it.querySelectorAll('.complemento-select')].map(s => s.selectedOptions[0]?.textContent),
                            ...[...it.querySelectorAll('.complemento-descricao')].map(i => i.value),
                            ...[...it.querySelectorAll('.acabamento-select')].map(s => s.selectedOptions[0]?.textContent),
                            ...[...it.querySelectorAll('.acabamento-descricao')].map(i => i.value),
                        ];
                        const bate = normalizarTexto(partes.join(' ')).includes(termo);
                        it.classList.toggle('filtrado-fora', !bate);
                        if (bate) visiveis++;
                    }});
                    if (btnLimparBuscaPecas) btnLimparBuscaPecas.hidden = !termo;
                    if (vazioBuscaPecas) vazioBuscaPecas.hidden = !termo || visiveis > 0;
                    if (infoBuscaPecas) infoBuscaPecas.textContent = termo ? `${{visiveis}} de ${{todos.length}} peças` : '';
                }};
                campoBuscaPecas?.addEventListener('input', aplicarFiltroPecas);
                btnLimparBuscaPecas?.addEventListener('click', () => {{
                    campoBuscaPecas.value = '';
                    aplicarFiltroPecas();
                    campoBuscaPecas.focus();
                }});
                const btnModoLista = document.getElementById('modo-lista');
                const btnModoAmbiente = document.getElementById('modo-ambiente');
                const renderizarAgrupamentoAmbiente = () => {{
                    itens.querySelectorAll('.grupo-ambiente-cabecalho').forEach(el => el.remove());
                    const todosItens = [...itens.querySelectorAll('.item-orcamento')];
                    if (modoAgrupamento !== 'ambiente') {{
                        todosItens.forEach(it => {{
                            it.style.order = '';
                            it.classList.remove('grupo-recolhido');
                        }});
                        return;
                    }}
                    const grupos = new Map();
                    todosItens.forEach(it => {{
                        const amb = (it.dataset.ambienteItem || '').trim() || 'Sem ambiente';
                        if (!grupos.has(amb)) grupos.set(amb, []);
                        grupos.get(amb).push(it);
                    }});
                    const nomesOrdenados = [...grupos.keys()].sort((a, b) => {{
                        if (a === 'Sem ambiente') return 1;
                        if (b === 'Sem ambiente') return -1;
                        return a.localeCompare(b, 'pt-BR');
                    }});
                    let ordem = 1;
                    nomesOrdenados.forEach(nomeGrupo => {{
                        const pecasGrupo = grupos.get(nomeGrupo);
                        const subtotalGrupo = pecasGrupo.reduce((s, el) => s + (Number(el.dataset.valorItem) || 0), 0);
                        const recolhido = gruposAmbienteRecolhidos.has(nomeGrupo);
                        const header = document.createElement('div');
                        header.className = 'grupo-ambiente-cabecalho';
                        header.style.order = String(ordem++);
                        const tituloSpan = document.createElement('span');
                        tituloSpan.textContent = `${{recolhido ? '▸' : '▾'}} ${{nomeGrupo}}`;
                        const metaSpan = document.createElement('span');
                        metaSpan.className = 'grupo-ambiente-meta';
                        metaSpan.textContent = `${{pecasGrupo.length}} ${{pecasGrupo.length === 1 ? 'peça' : 'peças'}} · ${{formatarMoeda(subtotalGrupo)}}`;
                        header.append(tituloSpan, metaSpan);
                        header.addEventListener('click', () => {{
                            if (gruposAmbienteRecolhidos.has(nomeGrupo)) gruposAmbienteRecolhidos.delete(nomeGrupo);
                            else gruposAmbienteRecolhidos.add(nomeGrupo);
                            renderizarAgrupamentoAmbiente();
                        }});
                        itens.append(header);
                        pecasGrupo.forEach(it => {{
                            it.style.order = String(ordem++);
                            it.classList.toggle('grupo-recolhido', recolhido);
                        }});
                    }});
                }};
                btnModoLista?.addEventListener('click', () => {{
                    modoAgrupamento = 'lista';
                    btnModoLista.classList.add('ativo');
                    btnModoAmbiente?.classList.remove('ativo');
                    renderizarAgrupamentoAmbiente();
                }});
                btnModoAmbiente?.addEventListener('click', () => {{
                    modoAgrupamento = 'ambiente';
                    btnModoAmbiente.classList.add('ativo');
                    btnModoLista?.classList.remove('ativo');
                    renderizarAgrupamentoAmbiente();
                }});
                document.getElementById('ir-pagamento')?.addEventListener('click', () => {{
                    document.getElementById('secao-pagamento')?.scrollIntoView({{ behavior: 'smooth', block: 'start' }});
                }});
                document.getElementById('voltar-topo')?.addEventListener('click', () => {{
                    document.getElementById('topo-orcamento')?.scrollIntoView({{ behavior: 'smooth', block: 'start' }});
                }});
                document.querySelectorAll('[data-entrada-pct]').forEach(btn => {{
                    btn.addEventListener('click', () => {{
                        const pct = Number(btn.dataset.entradaPct) || 0;
                        const valorEntrada = Math.round((ultimoTotalCalculado * pct / 100) * 100) / 100;
                        const campoEntrada = document.querySelector('[name="entrada_valor"]');
                        if (campoEntrada) {{
                            campoEntrada.value = valorEntrada.toFixed(2);
                            rascunhoAlteradoPeloUsuario = true;
                            atualizar();
                            salvarRascunho(true);
                        }}
                    }});
                }});
                document.querySelectorAll('.descartar-rascunho').forEach(btn => {{
                    btn.addEventListener('click', () => {{
                        const rid = btn.dataset.rascunhoId;
                        fetch('/excluir_rascunho_orcamento', {{
                            method: 'POST',
                            headers: {{ 'Content-Type': 'application/json' }},
                            body: JSON.stringify({{ id: rid }})
                        }}).then(() => {{
                            try {{ localStorage.removeItem(`orcamento-rascunho-v2:${{vendedorAtualId}}:${{rid}}`); }} catch {{}}
                            btn.closest('.rascunho-card')?.remove();
                            const restam = document.querySelectorAll('.rascunho-card').length;
                            const qtdEl = document.querySelector('.rascunhos-qtd');
                            if (qtdEl) qtdEl.textContent = `(${{restam}})`;
                            if (restam === 0) document.getElementById('painel-rascunhos')?.remove();
                        }});
                    }});
                }});
                document.getElementById('adicionar-item-rodape')?.addEventListener('click', () => {{ rascunhoAlteradoPeloUsuario = true; adicionarItem(null, true); salvarRascunho(true); }});
                document.getElementById('recolher-todos').addEventListener('click', () => {{
                    itens.querySelectorAll('.item-orcamento').forEach(it => alternarRecolhido(it, true));
                }});
                document.getElementById('expandir-todos').addEventListener('click', () => {{
                    itens.querySelectorAll('.item-orcamento').forEach(it => alternarRecolhido(it, false));
                }});
                formulario.addEventListener('invalid', evento => {{
                    const item = evento.target.closest('.item-orcamento');
                    if (item && item.classList.contains('recolhido')) alternarRecolhido(item, false);
                    const subLinha = evento.target.closest('.complemento-linha, .acabamento-linha');
                    if (subLinha && subLinha.classList.contains('recolhido')) alternarSubLinha(subLinha, false);
                    evento.target.closest('.complementos, .acabamentos')?.classList.remove('secao-recolhida');
                }}, true);

                ligarBusca(document.getElementById('busca-cliente'), document.querySelector('[name="cliente_id"]'));
                document.querySelector('[name="entrada_valor"]').addEventListener('input', atualizar);
                document.querySelector('[name="desconto_percentual"]').addEventListener('input', atualizar);
                document.querySelector('[name="gordura_percentual"]').addEventListener('input', atualizar);
                formulario.addEventListener('input', () => salvarRascunho(true));
                formulario.addEventListener('change', () => salvarRascunho(true));
                const backdropVal = document.getElementById('validacao-backdrop');
                const listaVal = document.getElementById('validacao-lista');
                const tituloVal = document.getElementById('validacao-titulo');
                const subtituloVal = document.getElementById('validacao-subtitulo');
                const btnConfirmarVal = document.getElementById('validacao-confirmar');
                let idsIniciaisVal = [];
                let errosIniciaisMapa = new Map();

                const fecharValidacao = () => {{
                    backdropVal.classList.remove('visible');
                    backdropVal.setAttribute('aria-hidden', 'true');
                    document.body.style.overflow = '';
                }};

                const obterTotalFinalAtual = () => {{
                    atualizar();
                    const texto = document.getElementById('total-orcamento').textContent || 'R$ 0,00';
                    const limpo = texto.replace(/[^0-9,-]/g, '').replace(',', '.');
                    return Math.round((parseFloat(limpo) || 0) * 100) / 100;
                }};

                const coletarPendencias = () => {{
                    const pendencias = [];
                    const totalFinal = obterTotalFinalAtual();

                    const selCliente = formulario.querySelector('[name="cliente_id"]');
                    if (!selCliente.value.trim()) {{
                        pendencias.push({{
                            id: 'geral-cliente',
                            titulo: '1. Cliente não selecionado',
                            motivo: 'Escolha um cliente para gerar o orçamento.',
                            el: selCliente,
                            tipo: 'select'
                        }});
                    }}

                    const listaItens = [...itens.querySelectorAll('.item-orcamento')];
                    listaItens.forEach(it => it.classList.remove('com-erro'));

                    if (!listaItens.length) {{
                        pendencias.push({{
                            id: 'geral-sem-itens',
                            titulo: '2. Nenhuma peça adicionada',
                            motivo: 'Adicione pelo menos uma peça antes de gerar o orçamento.',
                            el: null,
                            tipo: 'acao'
                        }});
                    }}

                    listaItens.forEach((item, idx) => {{
                        const campoDesc = item.querySelector('[name="item_descricao"]');
                        const selMat = item.querySelector('[name="item_material_id"]');
                        const campoComp = item.querySelector('[name="item_comprimento"]');
                        const campoLarg = item.querySelector('[name="item_largura"]');
                        const nomeItem = campoDesc.value.trim() ? `Item ${{idx + 1}} · ${{campoDesc.value.trim()}}` : `Item ${{idx + 1}}`;
                        const errosAntes = pendencias.length;

                        if (!campoDesc.value.trim()) {{
                            pendencias.push({{
                                id: `item-${{idx}}-desc`,
                                titulo: `${{nomeItem}} · Nome da peça vazio`,
                                motivo: 'Informe o nome da peça (ex.: Bancada da cozinha, Soleira).',
                                el: campoDesc,
                                item,
                                tipo: 'text',
                                placeholder: 'Ex.: Bancada da cozinha'
                            }});
                        }}
                        if (!selMat.value.trim()) {{
                            pendencias.push({{
                                id: `item-${{idx}}-mat`,
                                titulo: `${{nomeItem}} · Pedra ou rodapé não selecionado`,
                                motivo: 'Escolha um material cadastrado.',
                                el: selMat,
                                item,
                                tipo: 'select'
                            }});
                        }}
                        const vComp = Number(campoComp.value);
                        if (!campoComp.value || !Number.isFinite(vComp) || vComp <= 0) {{
                            pendencias.push({{
                                id: `item-${{idx}}-comp`,
                                titulo: `${{nomeItem}} · Comprimento inválido`,
                                motivo: 'O comprimento deve ser maior que zero (em metros).',
                                el: campoComp,
                                item,
                                tipo: 'number',
                                step: '0.0001'
                            }});
                        }}
                        if (!campoLarg.readOnly) {{
                            const vLarg = Number(campoLarg.value);
                            if (!campoLarg.value || !Number.isFinite(vLarg) || vLarg <= 0) {{
                                pendencias.push({{
                                    id: `item-${{idx}}-larg`,
                                    titulo: `${{nomeItem}} · Largura inválida`,
                                    motivo: 'A largura deve ser maior que zero (em metros).',
                                    el: campoLarg,
                                    item,
                                    tipo: 'number',
                                    step: '0.0001'
                                }});
                            }}
                        }}

                        item.querySelectorAll('.complemento-linha').forEach((linha, cIdx) => {{
                            const sel = linha.querySelector('.complemento-select');
                            const desc = linha.querySelector('.complemento-descricao');
                            const med = linha.querySelector('.complemento-comprimento');
                            const larg = linha.querySelector('.complemento-largura');
                            const opc = sel.selectedOptions[0];
                            const unid = opc?.dataset.unidade || 'm²';
                            const porUn = unid === 'unidade';
                            const porArea = unid === 'm²' || unid === 'm² + linear';
                            const rot = `${{nomeItem}} · Adicional ${{cIdx + 1}}`;

                            if (!sel.value && !desc.value.trim()) {{
                                pendencias.push({{
                                    id: `item-${{idx}}-comp-${{cIdx}}-desc`,
                                    titulo: `${{rot}} · Nome obrigatório`,
                                    motivo: 'Adicional personalizado precisa de um nome.',
                                    el: desc,
                                    item,
                                    tipo: 'text',
                                    placeholder: 'Ex.: Saia, Frontão'
                                }});
                            }}
                            const vMed = Number(med.value);
                            if (!med.value || !Number.isFinite(vMed) || vMed <= 0 || (porUn && !Number.isInteger(vMed))) {{
                                pendencias.push({{
                                    id: `item-${{idx}}-comp-${{cIdx}}-med`,
                                    titulo: `${{rot}} · ${{porUn ? 'Quantidade inválida (use inteiro)' : 'Comprimento inválido'}}`,
                                    motivo: porUn ? 'Digite um número inteiro maior que zero.' : 'A medida deve ser maior que zero.',
                                    el: med,
                                    item,
                                    tipo: 'number',
                                    step: porUn ? '1' : '0.0001'
                                }});
                            }}
                            if (porArea && unid !== 'm² + linear') {{
                                const vL = Number(larg.value);
                                if (!larg.value || !Number.isFinite(vL) || vL <= 0) {{
                                    pendencias.push({{
                                        id: `item-${{idx}}-comp-${{cIdx}}-larg`,
                                        titulo: `${{rot}} · Largura inválida`,
                                        motivo: 'A largura do adicional deve ser maior que zero.',
                                        el: larg,
                                        item,
                                        tipo: 'number',
                                        step: '0.0001'
                                    }});
                                }}
                            }}
                        }});

                        item.querySelectorAll('.acabamento-linha').forEach((linha, aIdx) => {{
                            const sel = linha.querySelector('.acabamento-select');
                            const desc = linha.querySelector('.acabamento-descricao');
                            const med = linha.querySelector('.acabamento-quantidade');
                            const larg = linha.querySelector('.acabamento-largura');
                            const opc = sel.selectedOptions[0];
                            const unid = opc?.dataset.unidade || 'metro linear';
                            const porUn = unid === 'unidade';
                            const rot = `${{nomeItem}} · Acabamento ${{aIdx + 1}}`;

                            if (!sel.value) {{
                                pendencias.push({{
                                    id: `item-${{idx}}-acab-${{aIdx}}-id`,
                                    titulo: `${{rot}} · Serviço não selecionado`,
                                    motivo: 'Escolha um acabamento ou serviço cadastrado.',
                                    el: sel,
                                    item,
                                    tipo: 'select'
                                }});
                            }}
                            if (!desc.hidden && !desc.value.trim()) {{
                                pendencias.push({{
                                    id: `item-${{idx}}-acab-${{aIdx}}-desc`,
                                    titulo: `${{rot}} · Descrição / local vazio`,
                                    motivo: 'Informe onde será aplicado o acabamento.',
                                    el: desc,
                                    item,
                                    tipo: 'text',
                                    placeholder: 'Ex.: frente, recorte central'
                                }});
                            }}
                            const vMed = Number(med.value);
                            if (!med.value || !Number.isFinite(vMed) || vMed <= 0 || (porUn && !Number.isInteger(vMed))) {{
                                pendencias.push({{
                                    id: `item-${{idx}}-acab-${{aIdx}}-med`,
                                    titulo: `${{rot}} · ${{porUn ? 'Quantidade inválida (use inteiro)' : 'Medida inválida'}}`,
                                    motivo: porUn ? 'Digite um número inteiro maior que zero.' : 'A medida deve ser maior que zero.',
                                    el: med,
                                    item,
                                    tipo: 'number',
                                    step: porUn ? '1' : '0.0001'
                                }});
                            }}
                            if (unid === 'm²') {{
                                const vL = Number(larg.value);
                                if (!larg.value || !Number.isFinite(vL) || vL <= 0) {{
                                    pendencias.push({{
                                        id: `item-${{idx}}-acab-${{aIdx}}-larg`,
                                        titulo: `${{rot}} · Largura inválida`,
                                        motivo: 'A largura do acabamento em m² deve ser maior que zero.',
                                        el: larg,
                                        item,
                                        tipo: 'number',
                                        step: '0.0001'
                                    }});
                                }}
                            }}
                        }});

                        if (pendencias.length > errosAntes) item.classList.add('com-erro');
                    }});

                    const selForma = formulario.querySelector('[name="forma_pagamento_id"]');
                    if (!selForma.value.trim()) {{
                        pendencias.push({{
                            id: 'pag-forma',
                            titulo: '3. Forma de pagamento não selecionada',
                            motivo: 'Escolha uma forma de pagamento.',
                            el: selForma,
                            tipo: 'select'
                        }});
                    }}

                    const campoDescPct = formulario.querySelector('[name="desconto_percentual"]');
                    const vDescPct = Number(campoDescPct.value || 0);
                    if (!Number.isFinite(vDescPct) || vDescPct < 0 || vDescPct > 100) {{
                        pendencias.push({{
                            id: 'pag-desc',
                            titulo: '3. Desconto fora do limite',
                            motivo: 'Informe um valor entre 0% e 100%.',
                            el: campoDescPct,
                            tipo: 'number',
                            step: '0.01'
                        }});
                    }}

                    const campoGord = formulario.querySelector('[name="gordura_percentual"]');
                    const vGord = Number(campoGord.value || 0);
                    if (!Number.isFinite(vGord) || vGord < 0) {{
                        pendencias.push({{
                            id: 'pag-gord',
                            titulo: '3. Gordura interna inválida',
                            motivo: 'A margem adicional não pode ser negativa (pode passar de 100%).',
                            el: campoGord,
                            tipo: 'number',
                            step: '0.01'
                        }});
                    }}

                    const campoPrazo = formulario.querySelector('[name="prazo_entrega_dias"]');
                    const vPrazo = Number(campoPrazo.value);
                    if (!campoPrazo.value || !Number.isInteger(vPrazo) || vPrazo < 1) {{
                        pendencias.push({{
                            id: 'pag-prazo',
                            titulo: '3. Prazo de entrega inválido',
                            motivo: 'Informe um número inteiro de dias (mínimo 1).',
                            el: campoPrazo,
                            tipo: 'number',
                            step: '1'
                        }});
                    }}

                    const campoEntrada = formulario.querySelector('[name="entrada_valor"]');
                    const vEntrada = Number(campoEntrada.value || 0);
                    if (!Number.isFinite(vEntrada) || vEntrada < 0) {{
                        pendencias.push({{
                            id: 'pag-entrada-neg',
                            titulo: '3. Entrada inválida',
                            motivo: 'O valor da entrada não pode ser negativo.',
                            el: campoEntrada,
                            tipo: 'number',
                            step: '0.01'
                        }});
                    }} else if (totalFinal > 0 && vEntrada - totalFinal > 0.001) {{
                        const excesso = Math.round((vEntrada - totalFinal) * 100) / 100;
                        pendencias.push({{
                            id: 'pag-entrada-maior',
                            titulo: '3. Entrada maior que o total do orçamento',
                            motivo: `Você informou ${{formatarMoeda(vEntrada)}}, mas o total é ${{formatarMoeda(totalFinal)}} (${{formatarMoeda(excesso)}} a mais).`,
                            el: campoEntrada,
                            tipo: 'number',
                            step: '0.01',
                            excesso: true,
                            totalFinal
                        }});
                    }}

                    return {{ pendencias, totalFinal }};
                }};

                const atualizarEstadoModal = () => {{
                    const {{ pendencias, totalFinal }} = coletarPendencias();
                    const mapaAtuais = new Map(pendencias.map(p => [p.id, p]));
                    document.getElementById('validacao-total').textContent = formatarMoeda(totalFinal);
                    const restantes = pendencias.length;
                    tituloVal.textContent = restantes === 0 ? 'Tudo pronto para gerar o orçamento' : 'Revisão necessária antes de gerar';
                    subtituloVal.textContent = restantes === 0
                        ? 'Todas as pendências foram corrigidas. Seus dados estão preservados.'
                        : `${{restantes}} ${{restantes === 1 ? 'pendência encontrada' : 'pendências encontradas'}} · Corrija abaixo sem perder o orçamento`;
                    btnConfirmarVal.disabled = restantes > 0;
                    btnConfirmarVal.textContent = restantes === 0 ? 'Confirmar e gerar orçamento' : `Corrija ${{restantes}} ${{restantes === 1 ? 'item' : 'itens'}}`;

                    listaVal.querySelectorAll('.validacao-card').forEach(card => {{
                        const id = card.dataset.erroId;
                        const atual = mapaAtuais.get(id);
                        const resolvido = !atual;
                        card.classList.toggle('resolvido', resolvido);
                        card.classList.toggle('excesso', !resolvido && Boolean(atual.excesso));
                        const msg = card.querySelector('.validacao-motivo');
                        if (msg) msg.textContent = resolvido ? 'Campo corrigido.' : atual.motivo;
                    }});

                    pendencias.forEach(p => {{
                        if (!listaVal.querySelector(`[data-erro-id="${{p.id}}"]`)) {{
                            listaVal.append(criarCardErro(p));
                        }}
                    }});
                }};

                const criarCardErro = p => {{
                    const card = document.createElement('div');
                    card.className = `validacao-card${{p.excesso ? ' excesso' : ''}}`;
                    card.dataset.erroId = p.id;

                    const topo = document.createElement('div');
                    topo.className = 'validacao-card-topo';
                    const info = document.createElement('div');
                    const strong = document.createElement('strong');
                    strong.textContent = p.titulo;
                    const small = document.createElement('small');
                    small.className = 'validacao-motivo';
                    small.textContent = p.motivo;
                    info.append(strong, small);
                    topo.append(info);

                    if (p.item) {{
                        const ver = document.createElement('button');
                        ver.type = 'button';
                        ver.className = 'validacao-ver-item';
                        ver.textContent = 'Ver item';
                        ver.addEventListener('click', () => {{
                            if (campoBuscaPecas && campoBuscaPecas.value) {{
                                campoBuscaPecas.value = '';
                                aplicarFiltroPecas();
                            }}
                            fecharValidacao();
                            alternarRecolhido(p.item, false);
                            if (p.el) {{
                                const subLinha = p.el.closest?.('.complemento-linha, .acabamento-linha');
                                if (subLinha) alternarSubLinha(subLinha, false);
                                p.el.closest?.('.complementos, .acabamentos')?.classList.remove('secao-recolhida');
                            }}
                            p.item.classList.add('destaque-revisao');
                            p.item.scrollIntoView({{ behavior: 'smooth', block: 'center' }});
                            setTimeout(() => p.item.classList.remove('destaque-revisao'), 2400);
                        }});
                        topo.append(ver);
                    }}
                    card.append(topo);

                    if (p.el) {{
                        const ctrl = document.createElement('div');
                        ctrl.className = 'validacao-controle';
                        let input;
                        if (p.tipo === 'select') {{
                            input = p.el.cloneNode(true);
                            input.removeAttribute('name');
                            input.removeAttribute('id');
                            input.value = p.el.value;
                            input.addEventListener('change', () => {{
                                p.el.value = input.value;
                                p.el.dispatchEvent(new Event('change', {{ bubbles: true }}));
                                atualizarEstadoModal();
                            }});
                        }} else {{
                            input = document.createElement('input');
                            input.type = p.tipo || 'text';
                            if (p.step) input.step = p.step;
                            if (p.placeholder) input.placeholder = p.placeholder;
                            input.value = p.el.value;
                            input.addEventListener('input', () => {{
                                p.el.value = input.value;
                                p.el.dispatchEvent(new Event('input', {{ bubbles: true }}));
                                atualizarEstadoModal();
                            }});
                        }}
                        ctrl.append(input);

                        if (p.excesso) {{
                            const btnAjustar = document.createElement('button');
                            btnAjustar.type = 'button';
                            btnAjustar.className = 'validacao-atalho';
                            btnAjustar.textContent = `Ajustar para ${{formatarMoeda(p.totalFinal)}}`;
                            btnAjustar.addEventListener('click', () => {{
                                const val = p.totalFinal.toFixed(2);
                                p.el.value = val;
                                input.value = val;
                                p.el.dispatchEvent(new Event('input', {{ bubbles: true }}));
                                atualizarEstadoModal();
                            }});
                            const btnZerar = document.createElement('button');
                            btnZerar.type = 'button';
                            btnZerar.className = 'btn-discreto validacao-atalho';
                            btnZerar.textContent = 'Zerar';
                            btnZerar.addEventListener('click', () => {{
                                p.el.value = '0.00';
                                input.value = '0.00';
                                p.el.dispatchEvent(new Event('input', {{ bubbles: true }}));
                                atualizarEstadoModal();
                            }});
                            ctrl.append(btnAjustar, btnZerar);
                        }}
                        card.append(ctrl);
                    }}
                    return card;
                }};

                const abrirValidacao = pendencias => {{
                    listaVal.innerHTML = '';
                    idsIniciaisVal = pendencias.map(p => p.id);
                    errosIniciaisMapa = new Map(pendencias.map(p => [p.id, p]));
                    pendencias.forEach(p => listaVal.append(criarCardErro(p)));
                    atualizarEstadoModal();
                    backdropVal.classList.add('visible');
                    backdropVal.setAttribute('aria-hidden', 'false');
                    document.body.style.overflow = 'hidden';
                    document.getElementById('validacao-fechar').focus();
                }};

                document.getElementById('validacao-fechar').addEventListener('click', fecharValidacao);
                document.getElementById('validacao-voltar').addEventListener('click', fecharValidacao);
                backdropVal.addEventListener('click', e => {{ if (e.target === backdropVal) fecharValidacao(); }});
                document.addEventListener('keydown', e => {{ if (e.key === 'Escape' && backdropVal.classList.contains('visible')) fecharValidacao(); }});
                btnConfirmarVal.addEventListener('click', () => {{
                    const {{ pendencias }} = coletarPendencias();
                    if (pendencias.length > 0) {{
                        atualizarEstadoModal();
                        return;
                    }}
                    envioLiberado = true;
                    if (timerAutosaveServidor) {{ clearTimeout(timerAutosaveServidor); timerAutosaveServidor = null; }}
                    fecharValidacao();
                    salvarRascunho(false);
                    formulario.submit();
                }});

                formulario.addEventListener('submit', evento => {{
                    if (envioLiberado) return;
                    const {{ pendencias }} = coletarPendencias();
                    if (pendencias.length > 0) {{
                        evento.preventDefault();
                        abrirValidacao(pendencias);
                        return;
                    }}
                    envioLiberado = true;
                    if (timerAutosaveServidor) {{ clearTimeout(timerAutosaveServidor); timerAutosaveServidor = null; }}
                    salvarRascunho(false);
                }});

                if (dadosEdicao) {{
                    document.querySelector('[name="cliente_id"]').value = dadosEdicao.cliente_id || '';
                    document.querySelector('[name="forma_pagamento_id"]').value = dadosEdicao.forma_pagamento_id || '';
                    document.querySelector('[name="entrada_valor"]').value = dadosEdicao.entrada_valor || 0;
                    document.querySelector('[name="observacoes"]').value = dadosEdicao.observacoes || '';
                    (dadosEdicao.itens || []).forEach(d => adicionarItem(d, true));
                    if ((dadosEdicao.itens || []).length > 1) {{
                        itens.querySelectorAll('.item-orcamento').forEach(it => alternarRecolhido(it, true));
                    }}
                }} else {{
                    const parametros = new URLSearchParams(window.location.search);
                    if (parametros.get('novo') === '1') {{
                        try {{
                            localStorage.removeItem(chaveRascunho);
                            localStorage.removeItem(chaveRascunhoLegado);
                            sessionStorage.removeItem(chaveRascunhoLegado);
                        }} catch {{}}
                        history.replaceState(null, '', '/orcamentos');
                    }}
                    let rascunho = rascunhoServidor;
                    if (!rascunho) {{
                        try {{
                            rascunho = JSON.parse(
                                localStorage.getItem(chaveRascunho)
                                || localStorage.getItem(chaveRascunhoLegado)
                                || sessionStorage.getItem(chaveRascunhoLegado)
                                || 'null'
                            );
                        }} catch {{}}
                    }}
                    if (rascunho && Array.isArray(rascunho.itens) && rascunho.itens.length) {{
                        restaurandoRascunho = true;
                        document.querySelector('[name="cliente_id"]').value = rascunho.cliente_id || '';
                        document.getElementById('busca-cliente').value = rascunho.busca_cliente || '';
                        document.querySelector('[name="forma_pagamento_id"]').value = rascunho.forma_pagamento_id || '';
                        document.querySelector('[name="entrada_valor"]').value = rascunho.entrada_valor || '0';
                        document.querySelector('[name="prazo_entrega_dias"]').value = rascunho.prazo_entrega_dias || '6';
                        document.querySelector('[name="desconto_percentual"]').value = rascunho.desconto_percentual || '0';
                        document.querySelector('[name="gordura_percentual"]').value = rascunho.gordura_percentual || '0';
                        document.querySelector('[name="observacoes"]').value = rascunho.observacoes || '';
                        rascunho.itens.forEach(d => adicionarItem(d, true));
                        restaurandoRascunho = false;
                        rascunhoAlteradoPeloUsuario = rascunhoTemConteudo(rascunho);
                        atualizar();
                        if (rascunhoServidor) {{
                            atualizarStatusAutosave('Rascunho carregado · salvo automaticamente', false, true);
                        }}
                    }} else {{
                        adicionarItem(null, false);
                    }}
                }}
            }})();
        </script>
        """,
        usuario,
    )

def renderizar_modelo_pdf(usuario=None):
    m = modelo_pdf()

    def lista(nome, rotulo):
        return f"<label>{rotulo} (um item por linha)</label><textarea name='{nome}' rows='{len(m[nome]) + 2}'>{escape(chr(10).join(m[nome]))}</textarea>"

    def campo(nome, rotulo):
        return f"<div><label>{rotulo}</label><input name='{nome}' value='{escape(m[nome])}'></div>"

    return pagina_base(
        "/gerencial",
        f"""
        <h2>Modelo do PDF do orçamento</h2>
        <div class="panel"><form method="POST" action="/salvar_modelo_pdf">
            <div class="linha"><div><label>Cor principal (faixas e títulos)</label><input type="color" name="cor_principal" value="{m['cor_principal']}"></div><div><label>Cor da linha TOTAL</label><input type="color" name="cor_total" value="{m['cor_total']}"></div></div>
            <div class="linha">{campo('titulo_orcamento', 'Título do orçamento')}{campo('titulo_pedido', 'Título do pedido aprovado')}</div>
            {campo('texto_liberacao', 'Texto abaixo do prazo de entrega')}
            {lista('condicoes', 'Condições de venda')}
            {lista('acessorios', 'Acessórios a serem entregues')}
            {lista('obra', 'Acabamento em obra')}
            {campo('confirmacao', 'Frase de confirmação')}
            <div class="linha">{campo('empresa', 'Empresa (assinatura)')}{campo('cnpj', 'CNPJ (assinatura)')}</div>
            <button type="submit">Salvar modelo</button>
        </form></div>
        """,
        usuario,
    )

def recebido_orcamento(numero):
    return sum(float(item.get('valor', 0)) for item in banco_recebimentos if item.get('orcamento_numero') == numero)

def renderizar_financeiro(usuario=None, inicio='', fim=''):
    hoje = datetime.now().date()
    previsao_entrega_padrao = (hoje + timedelta(days=6)).isoformat()
    inicio = inicio or hoje.replace(day=1).isoformat()
    fim = fim or hoje.isoformat()
    try:
        data_inicio = datetime.strptime(inicio, '%Y-%m-%d').date()
        data_fim = datetime.strptime(fim, '%Y-%m-%d').date()
    except ValueError:
        data_inicio = hoje.replace(day=1)
        data_fim = hoje
        inicio, fim = data_inicio.isoformat(), data_fim.isoformat()

    orcamentos_periodo = []
    for orcamento in banco_orcamentos:
        try:
            data_orcamento = datetime.strptime(orcamento.get('data', ''), '%Y-%m-%d').date()
        except ValueError:
            continue
        if data_inicio <= data_orcamento <= data_fim and orcamento.get('ativo', True):
            orcamentos_periodo.append(orcamento)

    recebimentos_periodo = [
        recebimento for recebimento in banco_recebimentos
        if inicio <= recebimento.get('data', '')[:10] <= fim
    ]
    vendas = []
    for item in banco_orcamentos:
        if not item.get('ativo', True) or item.get('status') not in ('Aprovado', 'Em produção', 'Concluído', 'Vendido'):
            continue
        data_venda = (item.get('aprovado_em') or item.get('data', ''))[:10]
        if inicio <= data_venda <= fim:
            vendas.append(item)
    total_vendido = sum(float(item.get('valor_total', 0)) for item in vendas)
    total_recebido = sum(float(item.get('valor', 0)) for item in recebimentos_periodo)
    saldos_abertos = {
        item.get('numero'): max(0, float(item.get('valor_total', 0)) - recebido_orcamento(item.get('numero')))
        for item in vendas
    }
    total_aberto = sum(saldos_abertos.values())
    classe_aberto = ' alerta' if total_aberto > 0 else ' zerado'
    total_orcado_periodo = sum(float(item['valor_total']) for item in orcamentos_periodo)

    por_vendedor = {}
    por_cliente = {}
    por_forma_pagamento = {}
    for orcamento in vendas:
        vendedor = orcamento.get('vendedor') or 'Não informado'
        cliente = orcamento.get('cliente_nome') or 'Não informado'
        valor_total = float(orcamento.get('valor_total', 0))
        por_vendedor[vendedor] = por_vendedor.get(vendedor, 0) + valor_total
        por_cliente[cliente] = por_cliente.get(cliente, 0) + valor_total
        forma = orcamento.get('forma_pagamento_nome') or 'Não informado'
        por_forma_pagamento[forma] = por_forma_pagamento.get(forma, 0) + valor_total
    linhas_vendedor = ''.join(f'<tr><td>{escape(nome)}</td><td>{moeda(valor_total)}</td></tr>' for nome, valor_total in sorted(por_vendedor.items(), key=lambda item: item[1], reverse=True)) or '<tr><td colspan="2" class="muted">Sem vendas aprovadas neste período.</td></tr>'
    linhas_cliente = ''.join(f'<tr><td>{escape(nome)}</td><td>{moeda(valor_total)}</td></tr>' for nome, valor_total in sorted(por_cliente.items(), key=lambda item: item[1], reverse=True)[:10]) or '<tr><td colspan="2" class="muted">Sem compras no período.</td></tr>'
    linhas_formas_ranking = ''.join(f'<tr><td>{escape(nome)}</td><td>{moeda(valor_total)}</td></tr>' for nome, valor_total in sorted(por_forma_pagamento.items(), key=lambda item: item[1], reverse=True)) or '<tr><td colspan="2" class="muted">Sem vendas confirmadas no período.</td></tr>'

    abertos = []
    for orcamento in vendas:
        saldo = saldos_abertos.get(orcamento.get('numero'), 0)
        if saldo > 0:
            abertos.append(f"<tr><td>{escape(orcamento['numero'])}</td><td>{escape(orcamento['cliente_nome'])}</td><td>{moeda(orcamento['valor_total'])}</td><td>{moeda(recebido_orcamento(orcamento['numero']))}</td><td>{moeda(saldo)}</td></tr>")
    linhas_abertos = ''.join(abertos) or '<tr><td colspan="5" class="muted">Nenhum saldo em aberto no período.</td></tr>'

    def tag_etapa_html(etapa):
        etapa_texto = str(etapa or 'Outro')
        etapa_normalizada = etapa_texto.casefold()
        classe, icone = ('entrada', '📥') if etapa_normalizada == 'entrada' else ('entrega', '🚚') if 'entrega' in etapa_normalizada else ('medicao', '📐') if 'medi' in etapa_normalizada else ('outra', '•')
        return f"<span class='tag-etapa {classe}'>{icone} {escape(etapa_texto)}</span>"

    linhas_parcelas = []
    for orcamento in vendas:
        parcelas = orcamento.get('parcelas_previstas') or [
            {'etapa': 'Pagamento', 'valor': float(orcamento.get('valor_total', 0)), 'data_prevista': ''}
        ]
        recebimentos = [item for item in banco_recebimentos if item.get('orcamento_numero') == orcamento.get('numero')]
        nomes_etapas = {parcela.get('etapa', '') for parcela in parcelas}
        recebido_etapa = {
            etapa: sum(float(item.get('valor', 0)) for item in recebimentos if item.get('descricao') == etapa)
            for etapa in nomes_etapas
        }
        parcial = sum(
            float(item.get('valor', 0)) for item in recebimentos
            if item.get('descricao') not in nomes_etapas
        )
        for parcela in parcelas:
            etapa = parcela.get('etapa', 'Pagamento')
            previsto = float(parcela.get('valor', 0))
            pago = min(previsto, recebido_etapa.get(etapa, 0))
            aberto_parcial = max(0, previsto - pago)
            aplicado = min(aberto_parcial, parcial)
            pago += aplicado
            parcial -= aplicado
            restante = max(0, previsto - pago)
            if restante > 0:
                etapa_html = tag_etapa_html(etapa)
                linhas_parcelas.append(
                    f"<tr><td>{escape(orcamento['numero'])}</td><td>{escape(orcamento['cliente_nome'])}</td>"
                    f"<td>{etapa_html}</td><td>{escape(parcela.get('data_prevista', '-'))}</td>"
                    f"<td>{moeda(previsto)}</td><td>{moeda(pago)}</td><td>{moeda(restante)}</td></tr>"
                )
    linhas_parcelas_html = ''.join(linhas_parcelas) or '<tr><td colspan="7" class="muted">Nenhuma parcela pendente no período.</td></tr>'

    cards_indicadores = f"""
        <div class='cards'>
            <div class='card'><span class='muted'>Vendido/aprovado</span><strong class='indicador-vendido'>{moeda(total_vendido)}</strong></div>
            <div class='card'><span class='muted'>Recebido no período</span><strong class='indicador-recebido'>{moeda(total_recebido)}</strong></div>
            <div class='card'><span class='muted'>Em aberto</span><strong class='indicador-aberto{classe_aberto}'>{moeda(total_aberto)}</strong></div>
            <div class='card'><span class='muted'>Orçado no período</span><strong class='indicador-orcado'>{moeda(total_orcado_periodo)}</strong></div>
        </div>
    """
    filtro_periodo = f"""<form method='GET' action='/financeiro' class='linha filtro-periodo'><div><label>De</label><input type='date' name='inicio' value='{escape(inicio)}'></div><div><label>Até</label><input type='date' name='fim' value='{escape(fim)}'></div><div><button type='submit'>Aplicar período</button></div></form>"""
    def pagina_com_abas_financeiras(lancamentos_html):
        return pagina_base('/financeiro', f"""
            <style>
                .financeiro-tabs {{ display:grid; grid-template-columns:repeat(2,minmax(220px,300px)); gap:10px; margin:0 0 22px; padding:0 0 14px; border-bottom:1px solid var(--line); background:transparent; }}
                .financeiro-tabs button {{ width:100%; min-height:46px; padding:10px 16px; border:1px solid #dce5e0; border-radius:10px; background:#fff; color:#53645c; text-align:left; box-shadow:0 2px 7px #20342e08; }}
                .financeiro-tabs button.ativa {{ border-color:var(--green); background:var(--green); color:#fff; box-shadow:0 5px 14px #276b5828; }}
                .financeiro-pane[hidden] {{ display:none; }}
                .financeiro-pane {{ display:grid; gap:16px; }}
                .financeiro-pane#financeiro-lancamentos {{ max-width:1080px; align-content:start; }}
                .financeiro-pane > .panel {{ padding:22px; border-radius:14px; }}
                .indicador-vendido {{ color:#24496b !important; }} .indicador-recebido {{ color:#268052 !important; }}
                .indicador-aberto.zerado {{ color:#77827d !important; }} .indicador-aberto.alerta {{ color:#bd5d32 !important; }}
                .indicador-orcado {{ color:#7654a6 !important; }}
                .ranking-grid {{ display:grid; grid-template-columns:repeat(2,minmax(0,1fr)); gap:16px; align-items:stretch; }}
                .ranking-card {{ height:100%; }} .tag-etapa {{ display:inline-flex; align-items:center; gap:5px; padding:4px 9px; border-radius:999px; font-size:12px; font-weight:650; white-space:nowrap; }}
                .tag-etapa.entrada {{ background:#e4f3e9; color:#286845; }} .tag-etapa.entrega {{ background:#e5f0fb; color:#315f8d; }}
                .tag-etapa.medicao {{ background:#fff2d5; color:#91621b; }} .tag-etapa.outra {{ background:#f0f1f0; color:#58635d; }}
                .financeiro-form {{ grid-template-columns:minmax(190px,1.5fr) minmax(130px,1fr) minmax(120px,.9fr) minmax(140px,1.1fr) minmax(140px,1fr) auto; align-items:end; margin:14px 0 0; }}
                .financeiro-form button {{ min-height:42px; width:auto; white-space:nowrap; }}
                .forma-pagamento-form {{ grid-template-columns:minmax(180px,1fr) minmax(220px,1.4fr) auto; align-items:end; }}
                @media(max-width:900px) {{ .financeiro-form {{ grid-template-columns:repeat(3,minmax(140px,1fr)); }} .financeiro-form button {{ width:100%; }} }}
                @media(max-width:700px) {{ .financeiro-tabs {{ grid-template-columns:1fr; }} .ranking-grid {{ grid-template-columns:1fr; }} .forma-pagamento-form {{ grid-template-columns:1fr; }} }}
            </style>
            <h2>Financeiro</h2>
            {filtro_periodo}
            <nav class='financeiro-tabs' aria-label='Seções do financeiro' role='tablist'>
                <button type='button' class='ativa' role='tab' aria-selected='true' data-pane='financeiro-visao'>📊 Visão Geral e Relatórios</button>
                <button type='button' role='tab' aria-selected='false' data-pane='financeiro-lancamentos'>💸 Lançamentos e Configurações</button>
            </nav>
            <section class='financeiro-pane' id='financeiro-visao' role='tabpanel'>{relatorios_html}</section>
            <section class='financeiro-pane' id='financeiro-lancamentos' role='tabpanel' hidden>{lancamentos_html}</section>
            <script>
                document.querySelectorAll('.financeiro-tabs [role="tab"]').forEach(botao => botao.addEventListener('click', () => {{
                    document.querySelectorAll('.financeiro-tabs [role="tab"]').forEach(aba => {{ const ativa = aba === botao; aba.classList.toggle('ativa', ativa); aba.setAttribute('aria-selected', ativa); }});
                    document.querySelectorAll('.financeiro-pane').forEach(painel => painel.hidden = painel.id !== botao.dataset.pane);
                }}));
            </script>
        """, usuario)

    formas = ''.join(
        f"<tr><td>{escape(forma['nome'])}</td><td>{escape(forma.get('descricao', ''))}</td><td><details><summary>Ações</summary><div class='acoes-menu'><form method='POST' action='/alterar_forma_pagamento'><input type='hidden' name='id' value='{escape(forma['id'])}'><label>Nome</label><input name='nome' value='{escape(forma['nome'])}' required><label>Descrição</label><input name='descricao' value='{escape(forma.get('descricao', ''))}'><button type='submit'>Salvar</button></form><form method='POST' action='/excluir_forma_pagamento'><input type='hidden' name='id' value='{escape(forma['id'])}'><button class='warning' type='submit'>Excluir forma</button></form></div></details></td></tr>"
        for forma in banco_formas_pagamento if forma.get('ativo', True)
    ) or '<tr><td colspan="3" class="muted">Nenhuma forma cadastrada.</td></tr>'
    recebimentos = ''.join(
        f"<tr><td>{escape(item.get('data', '')[:10])}</td><td>{escape(item.get('orcamento_numero', ''))}</td><td>{escape(item.get('cliente_nome', ''))}</td><td>{tag_etapa_html(item.get('descricao', ''))}</td><td>{moeda(item.get('valor', 0))}</td><td>{escape(item.get('usuario_nome', ''))}</td></tr>"
        for item in sorted(recebimentos_periodo, key=lambda item: item.get('data', ''), reverse=True)
    ) or '<tr><td colspan="6" class="muted">Sem recebimentos baixados no período.</td></tr>'
    auditoria = ''.join(
        f"<tr><td>{escape(item.get('data_hora', ''))}</td><td>{escape(item.get('usuario_nome', ''))}</td><td>{escape(item.get('acao', ''))}</td><td>{escape(item.get('entidade', ''))} {escape(item.get('entidade_id', ''))}</td><td>{escape(item.get('detalhes', ''))}</td></tr>"
        for item in reversed(banco_auditoria[-30:])
    ) or '<tr><td colspan="5" class="muted">Nenhuma alteração registrada.</td></tr>'
    relatorios_html = f"""
        {cards_indicadores}
        <div class='ranking-grid'>
            <div class='panel ranking-card'><h3>Formas de pagamento</h3><table><tr><th>Forma</th><th>Vendido</th></tr>{linhas_formas_ranking}</table></div>
            <div class='panel ranking-card'><h3>Clientes que mais compraram</h3><table><tr><th>Cliente</th><th>Compras</th></tr>{linhas_cliente}</table></div>
        </div>
        <div class='panel'><h3>Vendas por vendedor</h3><table><tr><th>Vendedor</th><th>Vendido</th></tr>{linhas_vendedor}</table></div>
        <div class='panel'><h3>Orçamentos com saldo em aberto</h3><table><tr><th>Orçamento</th><th>Cliente</th><th>Total</th><th>Recebido</th><th>Em aberto</th></tr>{linhas_abertos}</table><h3>Parcelas previstas pendentes</h3><table><tr><th>Orçamento</th><th>Cliente</th><th>Etapa</th><th>Previsão</th><th>Parcela</th><th>Recebido</th><th>Restante</th></tr>{linhas_parcelas_html}</table></div>
        <div class='panel'><h3>Recebimentos no período</h3><table><tr><th>Data</th><th>Orçamento</th><th>Cliente</th><th>Etapa</th><th>Valor</th><th>Responsável</th></tr>{recebimentos}</table></div>
        <details class='panel auditoria'><summary>Auditoria recente</summary><table><tr><th>Data/hora</th><th>Usuário</th><th>Ação</th><th>Registro</th><th>Detalhes</th></tr>{auditoria}</table></details>
    """

    if not pode_acessar(usuario, '/financeiro', escrever=True):
        formas_leitura = ''.join(
            f"<tr><td>{escape(forma.get('nome', ''))}</td><td>{escape(forma.get('descricao', ''))}</td></tr>"
            for forma in banco_formas_pagamento if forma.get('ativo', True)
        ) or '<tr><td colspan="2" class="muted">Nenhuma forma cadastrada.</td></tr>'
        lancamentos_html = f"<div class='panel'><h3>Formas de pagamento</h3><table><tr><th>Forma</th><th>Descrição</th></tr>{formas_leitura}</table></div>"
        return pagina_com_abas_financeiras(lancamentos_html)

    lancamentos_html = f"""
        <div class="panel"><h3>Formas de pagamento</h3><form method="POST" action="/salvar_forma_pagamento" class="forma-pagamento-form"><div><label>Nome</label><input name="nome" placeholder="Pix, cartão, transferência..." required></div><div><label>Descrição</label><input name="descricao"></div><button type="submit">Adicionar forma</button></form><table><tr><th>Forma</th><th>Descrição</th><th>Ações</th></tr>{formas}</table></div>
    """
    return pagina_com_abas_financeiras(lancamentos_html)
def campos_permissoes(permissoes=None):
    permissoes = permissoes or {}
    campos = []
    for rota, titulo in ABAS.items():
        nivel = permissoes.get(rota, 'nenhum')
        opcoes = ''.join(
            f"<option value='{valor}' {'selected' if nivel == valor else ''}>{rotulo}</option>"
            for valor, rotulo in [('nenhum', 'Sem acesso'), ('visualizar', 'Visualizar'), ('editar', 'Editar')]
        )
        campos.append(f"<div><label>{escape(titulo)}</label><select name='permissao_{escape(rota)}'>{opcoes}</select></div>")
    return ''.join(campos)

def renderizar_funcionarios(usuario=None):
    permissoes_opcoes = campos_permissoes()
    linhas_funcionarios = []
    for item in banco_usuarios:
        status = 'Administrador' if item.get('administrador') else 'Ativo' if item.get('ativo', True) else 'Inativo'
        permissoes_item = campos_permissoes(item.get('permissoes', {}))
        linhas_funcionarios.append(f"""
            <tr><td>{escape(item.get('nome', ''))}</td><td>{escape(item.get('login', ''))}</td><td>{status}</td>
            <td><details><summary>Alterar</summary><div class='acoes-menu'>
                <form method='POST' action='/alterar_funcionario'>
                    <input type='hidden' name='id' value='{escape(item['id'])}'>
                    <label>Nome</label><input name='nome' value='{escape(item.get('nome', ''))}' required>
                    <label>Login</label><input name='login' value='{escape(item.get('login', ''))}' required>
                    <label>Nova senha (deixe vazia para manter)</label><input name='senha' type='password' minlength='10'>
                    <div class='permissoes-grid'>{permissoes_item}</div>
                    <button type='submit'>Salvar permissões</button>
                </form>
                <form method='POST' action='/excluir_funcionario'><input type='hidden' name='id' value='{escape(item['id'])}'><button class='warning' type='submit'>Desativar funcionário</button></form>
            </div></details></td></tr>
        """)
    funcionarios = ''.join(linhas_funcionarios) or '<tr><td colspan="4" class="muted">Nenhum funcionário cadastrado.</td></tr>'
    return pagina_base('/funcionarios', f"""
        <style>.permissoes-grid {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(170px,1fr)); gap:10px; }} .acoes-menu {{ position:absolute; z-index:3; right:0; width:min(600px,80vw); max-height:70vh; overflow:auto; padding:12px; border:1px solid #d4ded9; border-radius:6px; background:#fff; box-shadow:0 8px 24px #18231e22; }} details {{ position:relative; }}</style>
        <h2>Funcionários e permissões</h2>
        <div class="panel"><h3>Cadastrar funcionário</h3><form method="POST" action="/salvar_funcionario"><div class="linha"><div><label>Nome</label><input name="nome" required></div><div><label>Login</label><input name="login" autocomplete="off" required></div><div><label>Senha (mínimo 10 caracteres)</label><input name="senha" type="password" minlength="10" required></div></div><div class="permissoes-grid">{permissoes_opcoes}</div><button type="submit">Cadastrar funcionário</button></form></div>
        <div class="panel"><h3>Equipe cadastrada</h3><table><tr><th>Nome</th><th>Login</th><th>Status</th><th>Permissões</th></tr>{funcionarios}</table></div>
    """, usuario)

def renderizar_inicio(usuario=None):
    ativos = [o for o in banco_orcamentos if o.get('ativo', True)]
    em_analise = sum(1 for o in ativos if o.get('status', 'Em análise') == 'Em análise')
    em_producao = sum(1 for o in ativos if o.get('status') in ('Aprovado', 'Em produção'))
    total_aprovado = sum(float(o.get('valor_total', 0)) for o in ativos if o.get('status') in ('Aprovado', 'Em produção', 'Concluído', 'Vendido'))
    total_clientes = sum(1 for c in banco_clientes if c.get('ativo', True))
    descricoes = {
        '/orcamentos': 'Criar novo orçamento',
        '/clientes': 'Cadastro e orçamentos por cliente',
        '/historico': 'Pedidos, aprovações e revisões',
        '/materiais': 'Materiais, acabamentos e preços',
        '/financeiro': 'Recebimentos e formas de pagamento',
        '/funcionarios': 'Equipe e permissões',
        '/gerencial': 'Cores, textos e condições do PDF',
    }
    cores = {'/orcamentos': '#276b58', '/clientes': '#3b7ea1', '/historico': '#8a6fb0', '/materiais': '#b77936', '/financeiro': '#2f8f6b', '/funcionarios': '#c0576b', '/gerencial': '#5c6f82'}
    tiles = ''.join(
        f"<a class='tile' href='{rota}' style='--cor:{cores.get(rota, '#276b58')}'><span class='tile-icone'>{icone_svg(rota)}</span><strong>{titulo}</strong><small>{descricoes.get(rota, '')}</small></a>"
        for rota, titulo in ABAS.items()
        if pode_acessar(usuario, rota) and (rota != '/funcionarios' or usuario.get('administrador'))
    )
    primeiro_nome = escape((usuario or {}).get('nome', '').split(' ')[0])
    return pagina_base('/inicio', f"""
        <style>
            .inicio-saudacao {{ margin: 0 0 4px; font-size: 26px; }}
            .inicio-kpis {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(190px, 1fr)); gap: 14px; margin: 18px 0 26px; }}
            .kpi {{ padding: 16px 18px; border-radius: 12px; background: #fff; border: 1px solid var(--line); }}
            .kpi span {{ display: block; color: var(--muted); font-size: 12px; margin-bottom: 6px; }}
            .kpi strong {{ font-size: 22px; color: var(--green-dark); }}
            .tiles {{ display: grid; grid-template-columns: repeat(auto-fill, minmax(210px, 1fr)); gap: 18px; }}
            .tile {{ display: flex; flex-direction: column; gap: 8px; padding: 22px; border-radius: 16px; background: #fff; border: 1px solid var(--line); text-decoration: none; color: var(--ink); transition: transform .15s ease, box-shadow .15s ease; }}
            .tile:hover {{ transform: translateY(-4px); box-shadow: 0 14px 28px #18231e1f; }}
            .tile-icone {{ display: grid; place-items: center; width: 56px; height: 56px; border-radius: 14px; background: color-mix(in srgb, var(--cor) 14%, white); color: var(--cor); }}
            .tile-icone svg {{ width: 30px; height: 30px; fill: none; stroke: currentColor; stroke-width: 1.7; stroke-linecap: round; stroke-linejoin: round; }}
            .tile strong {{ font-size: 16px; }}
            .tile small {{ color: var(--muted); font-size: 12.5px; }}
        </style>
        <h2 class="inicio-saudacao">Olá, {primeiro_nome}</h2>
        <p class="muted">Escolha um módulo para começar.</p>
        <div class="inicio-kpis">
            <div class="kpi"><span>Orçamentos em análise</span><strong>{em_analise}</strong></div>
            <div class="kpi"><span>Pedidos em produção</span><strong>{em_producao}</strong></div>
            <div class="kpi"><span>Total aprovado</span><strong>{moeda(total_aprovado)}</strong></div>
            <div class="kpi"><span>Clientes</span><strong>{total_clientes}</strong></div>
        </div>
        <div class="tiles">{tiles}</div>
    """, usuario)

def renderizar_pagina(caminho, usuario=None, parametros=None):
    rota = caminho if caminho in ABAS or caminho == '/inicio' else '/inicio'
    if rota == '/inicio':
        return renderizar_inicio(usuario)
    if rota == '/orcamentos':
        return renderizar_orcamentos(usuario, (parametros or {}).get('cliente', [''])[0], (parametros or {}).get('baixar', [''])[0], (parametros or {}).get('editar', [''])[0], (parametros or {}).get('sucesso', [''])[0] == '1', (parametros or {}).get('rascunho', [''])[0])
    if rota == '/clientes':
        return renderizar_clientes(usuario)
    if rota == '/historico':
        return renderizar_historico(usuario, (parametros or {}).get('ordem', ['recentes'])[0])
    if rota == '/materiais':
        return renderizar_materiais(usuario)
    if rota == '/gerencial':
        return renderizar_modelo_pdf(usuario)
    if rota == '/financeiro':
        return renderizar_financeiro(usuario)
    if rota == '/funcionarios':
        return renderizar_funcionarios(usuario)
    if rota == '/plano':
        return pagina_base('/plano', conteudo_plano_corte(banco_materiais, banco_orcamentos), usuario)
    return renderizar_orcamentos(usuario)

def renderizar_login():
    if not banco_usuarios:
        conteudo = """
        <h2>Configuração inicial</h2>
        <div class="panel login-panel">
            <img src="/logo.png" alt="Catalão Mármores e Granitos" class="logo-login">
            <p>Cadastre o primeiro administrador para começar a usar o sistema.</p>
            <form method="POST" action="/configurar_administrador">
                <div><label>Nome</label><input name="nome" required></div>
                <div><label>Login</label><input name="login" autocomplete="username" required></div>
                <div><label>Senha (mínimo 10 caracteres)</label><input name="senha" type="password" autocomplete="new-password" minlength="10" required></div>
                <button type="submit">Criar administrador</button>
            </form>
        </div>
        """
    else:
        conteudo = """
        <h2>Acessar sistema</h2>
        <div class="panel login-panel">
            <img src="/logo.png" alt="Catalão Mármores e Granitos" class="logo-login">
            <form method="POST" action="/entrar">
                <div><label>Login</label><input name="login" autocomplete="username" required></div>
                <div><label>Senha</label><input name="senha" type="password" autocomplete="current-password" required></div>
                <button type="submit">Entrar</button>
            </form>
        </div>
        """
    return pagina_base('', conteudo)

class MeuServidor(SimpleHTTPRequestHandler):
    def do_GET(self):
        url = urlparse(self.path)
        caminho = url.path or '/orcamentos'
        parametros = parse_qs(url.query)
        usuario = usuario_da_requisicao(self)

        if caminho == '/logo.png':
            if not os.path.isfile(LOGO_FILE):
                self.send_error(404)
                return
            with open(LOGO_FILE, 'rb') as imagem:
                conteudo_logo = imagem.read()
            self.send_response(200)
            self.send_header('Content-Type', 'image/png')
            self.send_header('Content-Length', str(len(conteudo_logo)))
            self.end_headers()
            self.wfile.write(conteudo_logo)
            return

        if caminho in ('/', '/login'):
            if usuario:
                redirecionar(self, '/inicio')
                return
            pagina = renderizar_login()
            self.send_response(200)
            self.send_header('Content-type', 'text/html; charset=utf-8')
            self.end_headers()
            self.wfile.write(pagina.encode('utf-8'))
            return

        if not banco_usuarios:
            redirecionar(self, '/login')
            return
        if not usuario:
            redirecionar(self, '/login')
            return

        if caminho == '/emitir_orcamento':
            if not (pode_acessar(usuario, '/historico') or pode_acessar(usuario, '/orcamentos')):
                self.send_error(403, 'Sem permissão para visualizar orçamentos')
                return
            numero = parametros.get('id', [''])[0]
            orcamento = next((item for item in banco_orcamentos if item['numero'] == numero), None)
            if not orcamento:
                self.send_response(404)
                self.end_headers()
                return

            try:
                inicio_pdf = time.time()
                arquivo_pdf = gerar_pdf_orcamento(orcamento)
                print(f"⏱️ PDF {numero} gerado em {time.time() - inicio_pdf:.1f} s", flush=True)
                with open(arquivo_pdf, 'rb') as arquivo:
                    conteudo = arquivo.read()
            except Exception:
                traceback.print_exc()
                self.pagina_erro(500, 'Não foi possível gerar o PDF deste orçamento.')
                return

            self.send_response(200)
            self.send_header('Content-Type', 'application/pdf')
            nome_download = os.path.basename(arquivo_pdf)
            nome_ascii = unicodedata.normalize('NFKD', nome_download).encode('ascii', 'ignore').decode('ascii') or 'orcamento.pdf'
            self.send_header('Content-Disposition', f"attachment; filename=\"{nome_ascii}\"; filename*=UTF-8''{quote(nome_download)}")
            self.send_header('Content-Length', str(len(conteudo)))
            self.end_headers()
            self.wfile.write(conteudo)
            return

        if caminho == '/restaurar':
            if not usuario.get('administrador'):
                self.send_error(403, 'Apenas administradores')
                return
            corpo = renderizar_restauracao(usuario).encode('utf-8')
            self.send_response(200)
            self.send_header('Content-Type', 'text/html; charset=utf-8')
            self.end_headers()
            self.wfile.write(corpo)
            return

        if caminho == '/backup':
            if not usuario.get('administrador'):
                self.send_error(403, 'Apenas administradores')
                return
            corpo = json.dumps(dados_geral, ensure_ascii=False, default=str).encode('utf-8')
            self.send_response(200)
            self.send_header('Content-Type', 'application/json; charset=utf-8')
            self.send_header('Content-Disposition', f"attachment; filename=backup_{datetime.now():%Y-%m-%d}.json")
            self.send_header('Content-Length', str(len(corpo)))
            self.end_headers()
            self.wfile.write(corpo)
            return

        if caminho == '/corrigir_orcamentos':
            if not usuario.get('administrador'):
                self.send_error(403, 'Apenas administradores')
                return
            corpo = renderizar_correcao(usuario).encode('utf-8')
            self.send_response(200)
            self.send_header('Content-Type', 'text/html; charset=utf-8')
            self.end_headers()
            self.wfile.write(corpo)
            return

        if caminho not in ABAS and caminho != '/inicio':
            self.send_error(404)
            return
        if caminho == '/funcionarios' and not usuario.get('administrador'):
            self.send_error(403, 'Apenas administradores podem gerenciar funcionários')
            return
        if not pode_acessar(usuario, caminho):
            self.send_error(403, 'Você não tem permissão para acessar esta aba')
            return

        if caminho == '/clientes':
            pagina = renderizar_clientes(usuario, parametros.get('q', [''])[0].strip())
        elif caminho == '/materiais':
            pagina = renderizar_materiais(usuario, parametros.get('q', [''])[0].strip())
        elif caminho == '/financeiro':
            pagina = renderizar_financeiro(usuario, parametros.get('inicio', [''])[0], parametros.get('fim', [''])[0])
        elif caminho == '/funcionarios':
            pagina = renderizar_funcionarios(usuario)
        else:
            pagina = renderizar_pagina(caminho, usuario, parametros)
        self.send_response(200)
        self.send_header("Content-type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(pagina.encode("utf-8"))

    def pagina_erro(self, status, mensagem):
        corpo = (
            "<!doctype html><meta charset='utf-8'><title>Atenção</title>"
            "<div style='font-family:sans-serif;max-width:520px;margin:60px auto;padding:0 16px'>"
            f"<h2>Não foi possível concluir</h2><p>{escape(mensagem)}</p>"
            "<button onclick='history.back()'>Voltar</button></div>"
        ).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', 'text/html; charset=utf-8')
        self.send_header('Content-Length', str(len(corpo)))
        self.end_headers()
        self.wfile.write(corpo)

    def do_POST(self):
        try:
            self.processar_post()
        except Exception:
            traceback.print_exc()
            self.pagina_erro(500, 'Ocorreu um erro interno. Avise o responsável pelo sistema.')

    def processar_post(self):
        tamanho_dados = int(self.headers.get('Content-Length', 0))
        dados_brutos = self.rfile.read(tamanho_dados).decode('utf-8')
        content_type = (self.headers.get('Content-Type') or '').lower()
        dados = {} if 'application/json' in content_type else parse_qs(dados_brutos, keep_blank_values=True)

        def valor(chave, padrao=''):
            return dados.get(chave, [padrao])[0]

        caminho = urlparse(self.path).path
        if caminho == '/configurar_administrador':
            if banco_usuarios:
                redirecionar(self, '/login')
                return
            nome = valor('nome').strip()
            login = valor('login').strip().casefold()
            senha = valor('senha')
            if not nome or not login or len(senha) < 10:
                redirecionar(self, '/login?erro=validacao')
                return
            administrador = {
                'id': novo_id('USR'),
                'nome': nome,
                'login': login,
                'senha_hash': criar_hash_senha(senha),
                'administrador': True,
                'permissoes': {rota: 'editar' for rota in ABAS},
                'ativo': True,
            }
            banco_usuarios.append(administrador)
            registrar_auditoria(administrador, 'criou', 'administrador', administrador['id'], 'Configuração inicial')
            token = secrets.token_urlsafe(32)
            SESSOES[token] = administrador['id']
            self.send_response(303)
            self.send_header('Location', '/inicio')
            self.send_header('Set-Cookie', f'sessao={token}; HttpOnly; SameSite=Lax; Path=/')
            self.end_headers()
            return

        if caminho == '/entrar':
            login = valor('login').strip().casefold()
            senha = valor('senha')
            usuario = next((item for item in banco_usuarios if item.get('login', '').casefold() == login and item.get('ativo', True)), None)
            if not usuario or not validar_senha(senha, usuario.get('senha_hash')):
                redirecionar(self, '/login?erro=credenciais')
                return
            token = secrets.token_urlsafe(32)
            SESSOES[token] = usuario['id']
            registrar_auditoria(usuario, 'entrou', 'sessao', usuario['id'])
            self.send_response(303)
            self.send_header('Location', '/inicio')
            self.send_header('Set-Cookie', f'sessao={token}; HttpOnly; SameSite=Lax; Path=/')
            self.end_headers()
            return

        if caminho == '/sair':
            usuario = usuario_da_requisicao(self)
            if usuario:
                registrar_auditoria(usuario, 'saiu', 'sessao', usuario['id'])
            cookie_header = self.headers.get('Cookie', '')
            cookies = SimpleCookie()
            cookies.load(cookie_header)
            cookie = cookies.get('sessao')
            if cookie:
                SESSOES.pop(cookie.value, None)
            redirecionar(self, '/login', limpar_sessao=True)
            return

        usuario = usuario_da_requisicao(self)
        if not usuario:
            redirecionar(self, '/login')
            return

        if caminho == '/corrigir_orcamentos':
            if not usuario.get('administrador'):
                self.send_error(403, 'Apenas administradores')
                return
            if not fazer_backup():
                self.pagina_erro(500, 'O backup falhou, por isso nada foi alterado.')
                return
            corrigir_orcamentos(usuario)
            redirecionar(self, '/corrigir_orcamentos')
            return

        if caminho == '/restaurar':
            if not usuario.get('administrador'):
                self.send_error(403, 'Apenas administradores')
                return
            escolhido, arquivo = valor('backup'), valor('conteudo')
            if valor('confirmacao').strip() != 'RESTAURAR' or bool(escolhido) == bool(arquivo):
                self.pagina_erro(400, 'Nada foi alterado. Escolha um backup OU um arquivo e digite RESTAURAR.')
                return
            try:
                if escolhido:
                    if not armazenamento or escolhido not in armazenamento.listar_backups():
                        raise ValueError('Backup não encontrado.')
                    novo = armazenamento.ler_backup(escolhido)
                else:
                    novo = json.loads(arquivo.lstrip('\ufeff'))
                restaurar_dados(novo, usuario, escolhido or 'arquivo enviado')
            except ValueError as erro:
                self.pagina_erro(400, f'Nada foi alterado. {erro}')
                return
            redirecionar(self, '/inicio')
            return

        if caminho == '/plano_pdf':
            if not pode_acessar(usuario, '/plano'):
                self.send_error(403, 'Sem permissão')
                return
            projeto_json = valor('projeto', '')
            try:
                projeto = json.loads(projeto_json)
            except (ValueError, TypeError):
                self.send_error(400, 'JSON inválido')
                return
            nome_pdf = f'plano_{datetime.now().strftime("%Y%m%d%H%M%S")}.pdf'
            caminho_pdf = os.path.join(PDF_DIR, nome_pdf)
            try:
                gerar_pdf_plano(projeto, caminho_pdf, LOGO_FILE)
                with open(caminho_pdf, 'rb') as arq:
                    conteudo_pdf = arq.read()
                self.send_response(200)
                self.send_header('Content-Type', 'application/pdf')
                self.send_header('Content-Disposition', f'attachment; filename="{nome_pdf}"')
                self.send_header('Content-Length', str(len(conteudo_pdf)))
                self.end_headers()
                self.wfile.write(conteudo_pdf)
            except Exception as erro:
                self.send_error(500, f'Erro ao gerar PDF: {erro}')
            return

        rotas_post = {
            '/salvar_cliente': '/clientes',
            '/alterar_cliente': '/clientes',
            '/excluir_cliente': '/clientes',
            '/salvar_material': '/materiais',
            '/alterar_material': '/materiais',
            '/excluir_material': '/materiais',
            '/salvar_orcamento': '/orcamentos',
            '/salvar_rascunho_orcamento': '/orcamentos',
            '/excluir_rascunho_orcamento': '/orcamentos',
            '/salvar_forma_pagamento': '/financeiro',
            '/salvar_modelo_pdf': '/gerencial',
            '/alterar_forma_pagamento': '/financeiro',
            '/excluir_forma_pagamento': '/financeiro',
            '/registrar_recebimento': '/financeiro',
            '/alterar_orcamento': '/historico',
            '/aprovar_orcamento': '/historico',
            '/concluir_orcamento': '/historico',
            '/excluir_orcamento': '/historico',
            '/salvar_funcionario': '/funcionarios',
            '/alterar_funcionario': '/funcionarios',
            '/excluir_funcionario': '/funcionarios',
        }
        rota_permitida = rotas_post.get(caminho)
        if not rota_permitida or not pode_acessar(usuario, rota_permitida, escrever=True):
            self.send_error(403, 'Você não tem permissão para realizar esta alteração')
            return
        if rota_permitida == '/funcionarios' and not usuario.get('administrador'):
            self.send_error(403, 'Apenas administradores podem gerenciar funcionários')
            return

        if caminho in ('/salvar_rascunho_orcamento', '/excluir_rascunho_orcamento'):
            try:
                payload_json = json.loads(dados_brutos or '{}')
            except json.JSONDecodeError:
                payload_json = {}
            rid = str(payload_json.get('id', '')).strip()
            if caminho == '/salvar_rascunho_orcamento':
                reg = salvar_rascunho_vendedor(usuario, rid, payload_json.get('rascunho') or {})
                resposta = json.dumps({'ok': bool(reg), 'id': rid, 'atualizado_em': reg['atualizado_em'] if reg else ''}).encode('utf-8')
            else:
                ok = excluir_rascunho_vendedor(usuario, rid)
                resposta = json.dumps({'ok': ok, 'id': rid}).encode('utf-8')
            self.send_response(200)
            self.send_header('Content-Type', 'application/json; charset=utf-8')
            self.send_header('Content-Length', str(len(resposta)))
            self.end_headers()
            self.wfile.write(resposta)
            return

        if caminho == '/salvar_cliente':
            nome = valor('nome').strip()
            if nome:
                cliente_id = novo_id('CLI')
                banco_clientes.append({
                    "id": cliente_id,
                    "nome": nome,
                    "telefone": valor('telefone', ''),
                    "endereco": valor('endereco', valor('cidade', '')),
                    "observacoes": valor('observacoes', ''),
                    "ativo": True,
                })
                registrar_auditoria(usuario, 'criou', 'cliente', cliente_id, nome)
            self.send_response(303)
            self.send_header('Location', '/clientes')
            self.end_headers()
            return

        if caminho == '/alterar_cliente':
            cliente = next((item for item in banco_clientes if item.get('id') == valor('id') and item.get('ativo', True)), None)
            nome = valor('nome').strip()
            if cliente and nome:
                cliente.update({
                    'nome': nome,
                    'telefone': valor('telefone', ''),
                    'endereco': valor('endereco', ''),
                    'observacoes': valor('observacoes', ''),
                })
                registrar_auditoria(usuario, 'alterou', 'cliente', cliente['id'], nome)
            redirecionar(self, '/clientes')
            return

        if caminho == '/excluir_cliente':
            cliente = next((item for item in banco_clientes if item.get('id') == valor('id') and item.get('ativo', True)), None)
            if cliente:
                cliente['ativo'] = False
                registrar_auditoria(usuario, 'excluiu', 'cliente', cliente['id'], cliente.get('nome', ''))
            redirecionar(self, '/clientes')
            return

        if caminho == '/salvar_material':
            codigo = valor('codigo').strip()
            nome = valor('nome').strip()
            if codigo and nome:
                tipo = valor('tipo', 'material')
                if tipo not in ('material', 'adicional', 'acabamento', 'servico'):
                    tipo = 'material'

                material_id = novo_id('MAT')
                preco_linear = 0.0
                largura_m = 0.0
                material_base_id = ''
                preco_principal = 0.0

                if tipo == 'material':
                    unidade = 'm²'
                    preco_principal = float(valor('preco_material', '0') or '0')
                elif tipo == 'adicional':
                    unidade = valor('unidade_adicional', 'm²')
                    if unidade not in ('m²', 'metro linear', 'unidade', 'm² + linear'):
                        unidade = 'm²'
                    base_id = valor('material_base_adicional', '__peca__')
                    preco_adicional = float(valor('preco_adicional', '0') or '0')
                    if unidade in ('m²', 'm² + linear'):
                        if base_id == '__peca__':
                            material_base_id = '__peca__'
                            preco_principal = 0.0
                        else:
                            base = next((m for m in banco_materiais if m.get('id') == base_id and m.get('ativo', True)), None)
                            if base:
                                material_base_id = base['id']
                                preco_principal = float(base['preco_unitario'])
                            else:
                                material_base_id = ''
                                preco_principal = preco_adicional
                        if unidade == 'm² + linear':
                            largura_m = float(valor('largura_adicional', '0') or '0')
                            preco_linear = float(valor('preco_linear_adicional', '0') or '0')
                    else:
                        preco_principal = preco_adicional
                elif tipo == 'acabamento':
                    unidade = valor('unidade_acabamento', 'm²')
                    if unidade not in ('m²', 'metro linear', 'unidade', 'm² + linear'):
                        unidade = 'm²'
                    preco_linear = float(valor('preco_linear', '0') or '0')
                    largura_m = float(valor('largura_m', '0') or '0')
                    base = next((m for m in banco_materiais if m.get('id') == valor('material_base_id') and m.get('ativo', True)), None)
                    material_base_id = base['id'] if base else ''
                    preco_principal = float(base['preco_unitario']) if base and unidade == 'm² + linear' else float(valor('preco_unitario', '0') or '0')
                else:
                    unidade = valor('unidade_servico', 'unidade')
                    if unidade not in ('m²', 'metro linear', 'unidade', 'm² + linear'):
                        unidade = 'unidade'
                    preco_principal = float(valor('preco_servico', '0') or '0')

                banco_materiais.append({
                    "id": material_id,
                    "tipo": tipo,
                    "codigo": codigo,
                    "nome": nome,
                    "categoria": valor('categoria', 'Geral'),
                    "unidade": unidade,
                    "preco_unitario": preco_principal,
                    "preco_linear": preco_linear,
                    "material_base_id": material_base_id,
                    "largura_m": largura_m,
                    "permite_auxiliar": valor('permite_auxiliar') == '1' if tipo in ('acabamento', 'servico') else False,
                    "ativo": True,
                })
                registrar_auditoria(usuario, 'criou', 'material', material_id, nome)
            self.send_response(303)
            self.send_header('Location', '/materiais')
            self.end_headers()
            return

        if caminho == '/alterar_material':
            material = next((item for item in banco_materiais if item.get('id') == valor('id') and item.get('ativo', True)), None)
            nome = valor('nome').strip()
            tipo = valor('tipo', 'material')
            unidade = valor('unidade', 'm²')
            try:
                preco = float(valor('preco_unitario', '0') or '0')
                preco_linear = float(valor('preco_linear', '0') or '0')
                largura_m = float(valor('largura_m', '0') or '0')
            except ValueError:
                preco = -1
                preco_linear = -1
                largura_m = -1

            base_id_req = valor('material_base_id', '')
            material_base_id = ''
            if tipo == 'adicional':
                if unidade in ('m²', 'm² + linear'):
                    if base_id_req == '__peca__':
                        material_base_id = '__peca__'
                        preco = 0.0
                    else:
                        base = next((m for m in banco_materiais if m.get('id') == base_id_req and m.get('ativo', True)), None)
                        if base:
                            material_base_id = base['id']
                            preco = float(base['preco_unitario'])
                    if unidade != 'm² + linear':
                        largura_m = 0.0
                        preco_linear = 0.0
                else:
                    largura_m = 0.0
                    preco_linear = 0.0
            elif tipo == 'acabamento':
                base = next((m for m in banco_materiais if m.get('id') == base_id_req and m.get('ativo', True)), None)
                material_base_id = base['id'] if base else ''
                if base and unidade == 'm² + linear':
                    preco = float(base['preco_unitario'])
            elif tipo == 'material':
                unidade = 'm²'
                largura_m = 0.0
                preco_linear = 0.0
            else:
                largura_m = 0.0
                preco_linear = 0.0

            if material and nome and tipo in ('material', 'adicional', 'acabamento', 'servico') and preco >= 0 and preco_linear >= 0 and largura_m >= 0:
                tipo_anterior = material.get('tipo', 'material')
                vinculado = any(
                    orcamento.get('material_id') == material['id']
                    or any(
                        item.get('material_id') == material['id']
                        or any(acab.get('acabamento_id') == material['id'] for acab in item.get('acabamentos', []))
                        or any(comp.get('adicional_id') == material['id'] for comp in item.get('complementos', []))
                        for item in orcamento.get('itens', [])
                    )
                    for orcamento in banco_orcamentos
                )
                if not vinculado or tipo == tipo_anterior:
                    material.update({
                        'tipo': tipo,
                        'codigo': valor('codigo').strip(),
                        'nome': nome,
                        'categoria': valor('categoria', 'Geral').strip(),
                        'unidade': 'm²' if tipo == 'material' else unidade if unidade in ('m²', 'metro linear', 'unidade', 'm² + linear') else 'm²',
                        'preco_unitario': preco,
                        'preco_linear': preco_linear,
                        'material_base_id': material_base_id,
                        'largura_m': largura_m,
                        'permite_auxiliar': valor('permite_auxiliar') == '1' if tipo in ('acabamento', 'servico') else False,
                    })
                    registrar_auditoria(usuario, 'alterou', 'material', material['id'], nome)
            redirecionar(self, '/materiais')
            return

        if caminho == '/excluir_material':
            material = next((item for item in banco_materiais if item.get('id') == valor('id') and item.get('ativo', True)), None)
            if material:
                material['ativo'] = False
                registrar_auditoria(usuario, 'excluiu', 'material', material['id'], material.get('nome', ''))
            redirecionar(self, '/materiais')
            return

        if caminho == '/salvar_modelo_pdf':
            def linhas_modelo(chave):
                return [linha.strip() for linha in valor(chave).splitlines() if linha.strip()]

            def cor_modelo(chave):
                cor = valor(chave).strip()
                return cor if len(cor) == 7 and cor.startswith('#') and all(c in '0123456789abcdefABCDEF' for c in cor[1:]) else MODELO_PDF_PADRAO[chave]

            dados_geral['modelo_pdf'] = {
                'cor_principal': cor_modelo('cor_principal'),
                'cor_total': cor_modelo('cor_total'),
                'titulo_orcamento': valor('titulo_orcamento').strip(),
                'titulo_pedido': valor('titulo_pedido').strip(),
                'texto_liberacao': valor('texto_liberacao').strip(),
                'condicoes': linhas_modelo('condicoes'),
                'acessorios': linhas_modelo('acessorios'),
                'obra': linhas_modelo('obra'),
                'confirmacao': valor('confirmacao').strip(),
                'empresa': valor('empresa').strip(),
                'cnpj': valor('cnpj').strip(),
            }
            registrar_auditoria(usuario, 'alterou', 'modelo_pdf', 'modelo', 'Modelo do PDF do orçamento')
            redirecionar(self, '/gerencial')
            return

        if caminho == '/salvar_forma_pagamento':
            nome = valor('nome').strip()
            if nome and not any(item.get('nome', '').casefold() == nome.casefold() and item.get('ativo', True) for item in banco_formas_pagamento):
                forma_id = novo_id('PAG')
                banco_formas_pagamento.append({'id': forma_id, 'nome': nome, 'descricao': valor('descricao').strip(), 'ativo': True})
                registrar_auditoria(usuario, 'criou', 'forma de pagamento', forma_id, nome)
            redirecionar(self, '/financeiro')
            return

        if caminho == '/alterar_forma_pagamento':
            forma = next((item for item in banco_formas_pagamento if item.get('id') == valor('id') and item.get('ativo', True)), None)
            nome = valor('nome').strip()
            if forma and nome:
                forma.update({'nome': nome, 'descricao': valor('descricao').strip()})
                registrar_auditoria(usuario, 'alterou', 'forma de pagamento', forma['id'], nome)
            redirecionar(self, '/financeiro')
            return

        if caminho == '/excluir_forma_pagamento':
            forma = next((item for item in banco_formas_pagamento if item.get('id') == valor('id') and item.get('ativo', True)), None)
            if forma:
                forma['ativo'] = False
                registrar_auditoria(usuario, 'excluiu', 'forma de pagamento', forma['id'], forma.get('nome', ''))
            redirecionar(self, '/financeiro')
            return

        if caminho == '/registrar_recebimento':
            numero = valor('orcamento_numero')
            orcamento = next((item for item in banco_orcamentos if item.get('numero') == numero), None)
            forma = next((item for item in banco_formas_pagamento if item.get('id') == valor('forma_pagamento_id') and item.get('ativo', True)), None)
            try:
                quantia = round(float(valor('valor')), 2)
            except ValueError:
                quantia = 0
            recebido = recebido_orcamento(numero)
            saldo = round(float(orcamento.get('valor_total', 0)) - recebido, 2) if orcamento else 0
            status_recebivel = ('Aprovado', 'Em produção', 'Concluído', 'Vendido')
            if orcamento and orcamento.get('status') in status_recebivel and forma and 0 < quantia <= saldo:
                recebimento_id = novo_id('REC')
                recebimento = {
                    'id': recebimento_id,
                    'orcamento_numero': numero,
                    'cliente_nome': orcamento.get('cliente_nome', ''),
                    'descricao': valor('etapa', 'Pagamento parcial'),
                    'forma_pagamento_id': forma['id'],
                    'forma_pagamento_nome': forma['nome'],
                    'valor': quantia,
                    'data': valor('data') or datetime.now().date().isoformat(),
                    'usuario_id': usuario['id'],
                    'usuario_nome': usuario['nome'],
                }
                banco_recebimentos.append(recebimento)
                registrar_auditoria(usuario, 'registrou recebimento', 'orçamento', numero, f'{moeda(quantia)} - {recebimento["descricao"]}')
            redirecionar(self, '/historico')
            return

        if caminho == '/salvar_funcionario':
            nome = valor('nome').strip()
            login = valor('login').strip().casefold()
            senha = valor('senha')
            login_existe = any(item.get('login', '').casefold() == login for item in banco_usuarios)
            if nome and login and len(senha) >= 10 and not login_existe:
                funcionario_id = novo_id('USR')
                permissoes = {rota: valor(f'permissao_{rota}', 'nenhum') for rota in ABAS}
                permissoes = {rota: nivel if nivel in ('nenhum', 'visualizar', 'editar') else 'nenhum' for rota, nivel in permissoes.items()}
                banco_usuarios.append({
                    'id': funcionario_id,
                    'nome': nome,
                    'login': login,
                    'senha_hash': criar_hash_senha(senha),
                    'administrador': False,
                    'permissoes': permissoes,
                    'ativo': True,
                })
                registrar_auditoria(usuario, 'cadastrou funcionário', 'funcionário', funcionario_id, f'{nome} ({login})')
            redirecionar(self, '/funcionarios')
            return

        if caminho == '/alterar_funcionario':
            funcionario = next((item for item in banco_usuarios if item.get('id') == valor('id') and item.get('ativo', True)), None)
            nome = valor('nome').strip()
            login = valor('login').strip().casefold()
            senha = valor('senha')
            login_existe = any(item.get('id') != valor('id') and item.get('login', '').casefold() == login for item in banco_usuarios)
            if funcionario and nome and login and not login_existe and (not senha or len(senha) >= 10):
                funcionario.update({'nome': nome, 'login': login})
                funcionario['permissoes'] = {
                    rota: valor(f'permissao_{rota}', 'nenhum')
                    if valor(f'permissao_{rota}', 'nenhum') in ('nenhum', 'visualizar', 'editar') else 'nenhum'
                    for rota in ABAS
                }
                if senha:
                    funcionario['senha_hash'] = criar_hash_senha(senha)
                registrar_auditoria(usuario, 'alterou funcionário', 'funcionário', funcionario['id'], f'{nome} ({login})')
            redirecionar(self, '/funcionarios')
            return

        if caminho == '/excluir_funcionario':
            funcionario = next((item for item in banco_usuarios if item.get('id') == valor('id') and item.get('ativo', True)), None)
            if funcionario and funcionario.get('id') != usuario.get('id'):
                if not funcionario.get('administrador') or sum(1 for item in banco_usuarios if item.get('administrador') and item.get('ativo', True)) > 1:
                    funcionario['ativo'] = False
                    registrar_auditoria(usuario, 'desativou funcionário', 'funcionário', funcionario['id'], funcionario.get('nome', ''))
                    for token, usuario_id in list(SESSOES.items()):
                        if usuario_id == funcionario['id']:
                            SESSOES.pop(token, None)
            redirecionar(self, '/funcionarios')
            return

        if caminho == '/alterar_orcamento':
            numero = valor('numero')
            orcamento = next((item for item in banco_orcamentos if item.get('numero') == numero and item.get('ativo', True)), None)
            try:
                entrada_valor = round(float(valor('entrada_valor', orcamento.get('entrada_valor', 0) if orcamento else 0)), 2)
                prazo_entrega_dias = int(valor('prazo_entrega_dias', orcamento.get('prazo_entrega_dias', 6) if orcamento else 6))
            except ValueError:
                entrada_valor = -1
                prazo_entrega_dias = 0
            if orcamento and 0 <= entrada_valor <= float(orcamento.get('valor_total', 0)) and prazo_entrega_dias > 0:
                total = float(orcamento.get('valor_total', 0))
                saldo = round(total - entrada_valor, 2)
                data_orcamento = datetime.strptime(orcamento.get('data', datetime.now().date().isoformat()), '%Y-%m-%d').date()
                orcamento['observacoes'] = valor('observacoes', '').strip()
                orcamento['entrada_valor'] = entrada_valor
                orcamento['entrada_percentual'] = round(entrada_valor * 100 / total, 2) if total else 0
                orcamento['prazo_entrega_dias'] = prazo_entrega_dias
                orcamento['parcelas_previstas'] = [
                    {'etapa': 'Entrada', 'valor': entrada_valor, 'data_prevista': data_orcamento.isoformat()},
                    {'etapa': 'Entrega do material', 'valor': saldo, 'data_prevista': (data_orcamento + timedelta(days=prazo_entrega_dias)).isoformat()},
                ]
                orcamento['revisao'] = int(orcamento.get('revisao', 0)) + 1
                orcamento['revisado_por'] = usuario['nome']
                orcamento['revisado_em'] = datetime.now().isoformat(timespec='seconds')
                registrar_auditoria(usuario, 'revisou orçamento', 'orçamento', numero, f"Revisão {orcamento['revisao']}")
            redirecionar(self, '/historico')
            return

        if caminho == '/aprovar_orcamento':
            numero = valor('numero')
            orcamento = next((item for item in banco_orcamentos if item.get('numero') == numero and item.get('ativo', True)), None)
            if orcamento and orcamento.get('status', 'Em análise') == 'Em análise':
                orcamento['status'] = 'Em produção'
                orcamento['aprovado'] = True
                orcamento['aprovado_por'] = usuario['nome']
                orcamento['aprovado_em'] = datetime.now().isoformat(timespec='seconds')
                registrar_auditoria(usuario, 'aprovou e iniciou produção', 'orçamento', numero)
            redirecionar(self, '/historico')
            return

        if caminho == '/concluir_orcamento':
            numero = valor('numero')
            orcamento = next((item for item in banco_orcamentos if item.get('numero') == numero and item.get('ativo', True)), None)
            if orcamento and orcamento.get('status') == 'Em produção':
                orcamento['status'] = 'Concluído'
                orcamento['concluido_por'] = usuario['nome']
                orcamento['concluido_em'] = datetime.now().isoformat(timespec='seconds')
                registrar_auditoria(usuario, 'concluiu orçamento', 'orçamento', numero)
            redirecionar(self, '/historico')
            return

        if caminho == '/excluir_orcamento':
            numero = valor('numero')
            orcamento = next((item for item in banco_orcamentos if item.get('numero') == numero and item.get('ativo', True)), None)
            if orcamento:
                orcamento['ativo'] = False
                orcamento['status'] = 'Cancelado'
                registrar_auditoria(usuario, 'arquivou orçamento', 'orçamento', numero)
            redirecionar(self, '/historico')
            return

        if caminho == '/salvar_orcamento':
            numero_novo = ''
            cliente_id = valor('cliente_id')
            cliente = next((item for item in banco_clientes if item['id'] == cliente_id), None)

            itens = []
            valor_total = 0.0
            try:
                materiais_ids = dados.get('item_material_id', [])
                descricoes = dados.get('item_descricao', [])
                comprimentos = dados.get('item_comprimento', [])
                larguras = dados.get('item_largura', [])
                observacoes_itens = dados.get('item_observacao', [])
                ambientes_itens = dados.get('item_ambiente', [])
                quantidades_pecas = dados.get('item_quantidade_pecas', [])
                
                if not (len(materiais_ids) == len(descricoes) == len(comprimentos) == len(larguras)):
                    raise ValueError('Itens incompletos')

                for indice, material_id in enumerate(materiais_ids):
                    material = next((item for item in banco_materiais if item['id'] == material_id and item.get('ativo', True) and (item.get('tipo', 'material') == 'material' or (item.get('tipo') == 'acabamento' and item.get('unidade') == 'm² + linear'))), None)
                    comprimento = float(comprimentos[indice])
                    largura = float(larguras[indice])
                    descricao = descricoes[indice].strip()
                    observacao_item = observacoes_itens[indice].strip() if indice < len(observacoes_itens) else ''
                    ambiente_item = ambientes_itens[indice].strip()[:100] if indice < len(ambientes_itens) else ''
                    qtd_pecas = int(quantidades_pecas[indice]) if indice < len(quantidades_pecas) and quantidades_pecas[indice] else 1
                    
                    if not material or not descricao or comprimento <= 0 or largura <= 0 or qtd_pecas < 1:
                        raise ValueError('Item inválido')

                    item_combinado = material.get('tipo') == 'acabamento' and material.get('unidade') == 'm² + linear'
                    if item_combinado:
                        largura = float(material.get('largura_m', 0) or 0)
                        if largura <= 0 or float(material.get('preco_linear', 0) or 0) < 0:
                            raise ValueError('Largura ou preço linear inválido no cadastro do acabamento')
                    area = comprimento * largura
                    preco_material = preco_m2_acabamento(material) if item_combinado else float(material['preco_unitario'])
                    preco_linear_item = float(material.get('preco_linear', 0) or 0) if item_combinado else 0
                    material_base = next((base for base in banco_materiais if base.get('id') == material.get('material_base_id') and base.get('ativo', True)), {}) if item_combinado else {}
                    total_item = (area * preco_material + comprimento * preco_linear_item) * qtd_pecas

                    complementos = []
                    comp_ids = dados.get(f'complemento_id_{indice}', [])
                    comp_lados = dados.get(f'complemento_lado_{indice}', [])
                    comp_descricoes = dados.get(f'complemento_descricao_{indice}', [])
                    comp_comprimentos = dados.get(f'complemento_comprimento_{indice}', [])
                    comp_larguras = dados.get(f'complemento_largura_{indice}', [])

                    if not (len(comp_ids) == len(comp_descricoes) == len(comp_comprimentos) == len(comp_larguras)):
                        raise ValueError('Adicionais da peça incompletos')

                    for pos_c, (adic_id, detalhe_c, comp_txt_c, larg_txt_c) in enumerate(zip(comp_ids, comp_descricoes, comp_comprimentos, comp_larguras)):
                        adic_id = adic_id.strip()
                        detalhe_c = detalhe_c.strip()
                        medida_c = float(comp_txt_c)
                        if medida_c <= 0:
                            raise ValueError('Medida do adicional inválida')

                        if adic_id:
                            adicional = next((m for m in banco_materiais if m['id'] == adic_id and m.get('ativo', True) and m.get('tipo') == 'adicional'), None)
                            if not adicional:
                                raise ValueError('Adicional inválido')
                            unidade_c = adicional.get('unidade', 'm²')
                            nome_c = adicional['nome']
                            base_id_c = adicional.get('material_base_id', '')
                            preco_lin_c = float(adicional.get('preco_linear', 0) or 0)

                            if unidade_c == 'unidade' and not medida_c.is_integer():
                                raise ValueError('Quantidade unitária deve ser um número inteiro')

                            if unidade_c in ('unidade', 'metro linear'):
                                larg_c = 0.0
                                area_c = 0.0
                                preco_m2_c = float(adicional.get('preco_unitario', 0) or 0)
                                subtotal_m2_c = medida_c * preco_m2_c
                                subtotal_lin_c = 0.0
                                subtotal_c = subtotal_m2_c * qtd_pecas
                                mat_id_c = ''
                                mat_nome_c = ''
                                mesmo_material = False
                            else:
                                larg_c = float(adicional.get('largura_m', 0) or 0) if unidade_c == 'm² + linear' else float(larg_txt_c)
                                if larg_c <= 0:
                                    raise ValueError('Largura do adicional inválida')
                                area_c = medida_c * larg_c
                                mesmo_material = base_id_c == '__peca__'
                                if mesmo_material:
                                    mat_comp = material_base if (item_combinado and material_base) else material
                                    mat_id_c = mat_comp['id']
                                    mat_nome_c = mat_comp['nome']
                                    preco_m2_c = preco_material
                                elif base_id_c:
                                    mat_comp = next((m for m in banco_materiais if m['id'] == base_id_c and m.get('ativo', True)), None)
                                    mat_id_c = mat_comp['id'] if mat_comp else ''
                                    mat_nome_c = mat_comp['nome'] if mat_comp else ''
                                    preco_m2_c = float(mat_comp['preco_unitario']) if mat_comp else float(adicional.get('preco_unitario', 0) or 0)
                                else:
                                    mat_id_c = ''
                                    mat_nome_c = ''
                                    preco_m2_c = float(adicional.get('preco_unitario', 0) or 0)
                                subtotal_m2_c = area_c * preco_m2_c
                                subtotal_lin_c = medida_c * preco_lin_c if unidade_c == 'm² + linear' else 0.0
                                subtotal_c = (subtotal_m2_c + subtotal_lin_c) * qtd_pecas
                        else:
                            if not detalhe_c:
                                raise ValueError('Nome do adicional personalizado inválido')
                            larg_c = float(larg_txt_c)
                            if larg_c <= 0:
                                raise ValueError('Largura do adicional inválida')
                            unidade_c = 'm²'
                            nome_c = detalhe_c
                            detalhe_c = ''
                            area_c = medida_c * larg_c
                            mesmo_material = True
                            mat_comp = material_base if (item_combinado and material_base) else material
                            mat_id_c = mat_comp['id']
                            mat_nome_c = mat_comp['nome']
                            preco_m2_c = preco_material
                            preco_lin_c = 0.0
                            subtotal_m2_c = area_c * preco_m2_c
                            subtotal_lin_c = 0.0
                            subtotal_c = subtotal_m2_c * qtd_pecas

                        complementos.append({
                            'adicional_id': adic_id,
                            'lado': comp_lados[pos_c] if pos_c < len(comp_lados) else 'manual',
                            'nome': nome_c,
                            'descricao': detalhe_c,
                            'unidade': unidade_c,
                            'material_id': mat_id_c,
                            'material_nome': mat_nome_c,
                            'mesmo_material': mesmo_material,
                            'medida': medida_c,
                            'comprimento': medida_c,
                            'largura': larg_c,
                            'area_m2': area_c,
                            'preco_material_m2': preco_m2_c,
                            'preco_linear': preco_lin_c,
                            'valor_m2': subtotal_m2_c * qtd_pecas,
                            'valor_linear': subtotal_lin_c * qtd_pecas,
                            'valor_total': subtotal_c,
                            'quantidade_pecas': qtd_pecas,
                        })
                        total_item += subtotal_c

                    acabamentos = []
                    acabamentos_ids = dados.get(f'acabamento_id_{indice}', [])
                    acabamentos_lados = dados.get(f'acabamento_lado_{indice}', [])
                    acabamentos_descricoes = dados.get(f'acabamento_descricao_{indice}', [])
                    acabamentos_quantidades = dados.get(f'acabamento_quantidade_{indice}', [])
                    acabamentos_larguras = dados.get(f'acabamento_largura_{indice}', [])
                    acabamentos_aux = dados.get(f'acabamento_aux_{indice}', [])
                    
                    if not (len(acabamentos_ids) == len(acabamentos_descricoes) == len(acabamentos_quantidades) == len(acabamentos_larguras)):
                        raise ValueError('Acabamentos incompletos')

                    for posicao_acabamento, (acabamento_id, detalhe, medida_texto, largura_texto) in enumerate(zip(acabamentos_ids, acabamentos_descricoes, acabamentos_quantidades, acabamentos_larguras)):
                        acabamento = next((item for item in banco_materiais if item['id'] == acabamento_id and item.get('tipo') in ('acabamento', 'servico')), None)
                        medida = float(medida_texto)
                        largura_acabamento = float(largura_texto)
                        detalhe = detalhe.strip()
                        if not acabamento or not detalhe or medida <= 0:
                            raise ValueError('Acabamento inválido')
                        
                        unidade = acabamento.get('unidade', 'metro linear')
                        if unidade == 'unidade' and not medida.is_integer():
                            raise ValueError('Quantidade unitária do acabamento deve ser um número inteiro')
                        preco_unitario = preco_m2_acabamento(acabamento)
                        preco_linear = float(acabamento.get('preco_linear', 0))
                        largura_cadastrada = float(acabamento.get('largura_m', 0) or 0)
                        registro_acabamento = {
                            'acabamento_id': acabamento['id'],
                            'lado': acabamentos_lados[posicao_acabamento] if posicao_acabamento < len(acabamentos_lados) else 'manual',
                            'nome': acabamento['nome'],
                            'descricao': detalhe,
                            'unidade': unidade,
                            'preco_unitario': preco_unitario,
                            'medida': medida,
                            'largura_m': largura_acabamento,
                            'auxiliar': posicao_acabamento < len(acabamentos_aux) and acabamentos_aux[posicao_acabamento] == '1',
                            'quantidade_pecas': qtd_pecas
                        }
                        
                        if unidade == 'm² + linear':
                            if largura_cadastrada <= 0 or preco_linear < 0:
                                raise ValueError('Largura da faixa ou tarifa linear inválida no cadastro')
                            quantidade_m2 = medida * largura_cadastrada
                            subtotal_m2 = quantidade_m2 * preco_unitario
                            subtotal_linear = medida * preco_linear
                            subtotal = (subtotal_m2 + subtotal_linear) * qtd_pecas
                            registro_acabamento.update({
                                'quantidade': medida,
                                'quantidade_m2': quantidade_m2,
                                'quantidade_linear': medida,
                                'altura_m': largura_cadastrada,
                                'preco_linear': preco_linear,
                                'valor_m2': subtotal_m2 * qtd_pecas,
                                'valor_linear': subtotal_linear * qtd_pecas,
                            })
                        else:
                            if unidade == 'm²' and largura_acabamento <= 0:
                                raise ValueError('Largura de acabamento inválida')
                            quantidade_acabamento = medida * largura_acabamento if unidade == 'm²' else medida
                            subtotal = quantidade_acabamento * preco_unitario * qtd_pecas
                            registro_acabamento['quantidade'] = quantidade_acabamento
                        
                        registro_acabamento['valor_total'] = subtotal
                        acabamentos.append(registro_acabamento)
                        total_item += subtotal

                    itens.append({
                        'descricao': descricao,
                        'ambiente': ambiente_item,
                        'observacao_item': observacao_item,
                        'material_id': material['id'],
                        'material_nome': material['nome'],
                        'comprimento': comprimento,
                        'largura': largura,
                        'area_m2': area,
                        'preco_material_m2': preco_material,
                        'valor_material': area * preco_material * qtd_pecas,
                        'unidade_principal': 'm² + linear' if item_combinado else 'm²',
                        'material_base_nome': material_base.get('nome', ''),
                        'preco_linear_principal': preco_linear_item,
                        'valor_linear_principal': comprimento * preco_linear_item * qtd_pecas,
                        'complementos': complementos,
                        'acabamentos': acabamentos,
                        'quantidade_pecas': qtd_pecas,
                        'valor_total': total_item,
                    })
                    valor_total += total_item
            except (ValueError, TypeError) as e:
                print("ERRO NO ORÇAMENTO:", e)
                itens = []
                
            forma_id = valor('forma_pagamento_id')
            forma_pagamento = next((item for item in banco_formas_pagamento if item.get('id') == forma_id and item.get('ativo', True)), None)
            try:
                entrada_valor = round(float(valor('entrada_valor', '0')), 2)
                prazo_entrega_dias = int(valor('prazo_entrega_dias', '6'))
                desconto_percentual = float(valor('desconto_percentual') or '0')
                gordura_percentual = float(valor('gordura_percentual') or '0')
            except ValueError:
                entrada_valor = -1
                prazo_entrega_dias = 0
                desconto_percentual = -1
                gordura_percentual = -1
            gordura_valida = (gordura_percentual == gordura_percentual) and (0 <= gordura_percentual < 1e9)
            if not (0 <= desconto_percentual <= 100 and gordura_valida):
                itens = []
            
            subtotal_itens = round(valor_total, 2)
            
            # DISTRIBUIÇÃO DA GORDURA: Multiplicamos o valor de cada item pela margem.
            # Assim, o preço do item no PDF já será o preço final com lucro.
            for item in itens:
                item['valor_total_com_gordura'] = round(float(item['valor_total']) * (1 + gordura_percentual / 100), 2)
            
            # O subtotal agora é a soma dos itens já com a gordura embutida
            subtotal_com_gordura = round(sum(float(item.get('valor_total_com_gordura', item['valor_total'])) for item in itens), 2)
            desconto_valor = round(subtotal_com_gordura * desconto_percentual / 100, 2)
            total_final = round(subtotal_com_gordura - desconto_valor, 2)
            if cliente and itens and forma_pagamento and 0 <= entrada_valor <= total_final and prazo_entrega_dias > 0:
                numero_edicao = valor('orcamento_numero').strip()
                orcamento_existente = next((o for o in banco_orcamentos if o.get('numero') == numero_edicao and o.get('ativo', True)), None)
                numero = orcamento_existente['numero'] if orcamento_existente else novo_numero_orcamento()
                numero_novo = numero
                primeiro_item = itens[0]
                nomes_materiais = ', '.join(dict.fromkeys(
                    [item['material_nome'] for item in itens]
                    + [comp['material_nome'] for item in itens for comp in item.get('complementos', []) if comp.get('material_nome')]
                ))
                valor_entrega = round(total_final - entrada_valor, 2)
                data_orcamento = datetime.now().date()
                dados_orcamento = {
                    "numero": numero,
                    "cliente_nome": cliente['nome'],
                    "cliente_id": cliente['id'],
                    "cliente_telefone": cliente.get('telefone', ''),
                    "cliente_endereco": cliente.get('endereco', cliente.get('cidade', '')),
                    "vendedor_id": usuario['id'],
                    "vendedor": usuario['nome'],
                    "forma_pagamento_id": forma_pagamento['id'],
                    "forma_pagamento_nome": forma_pagamento['nome'],
                    "entrada_valor": entrada_valor,
                    "entrada_percentual": round(entrada_valor * 100 / total_final, 2) if total_final else 0,
                    "prazo_entrega_dias": prazo_entrega_dias,
                    "subtotal_itens": subtotal_itens,
                    "gordura_percentual": gordura_percentual,
                    "subtotal_com_gordura": subtotal_com_gordura,
                    "desconto_percentual": desconto_percentual,
                    "desconto_valor": desconto_valor,
                    "parcelas_previstas": [
                        {'etapa': 'Entrada', 'valor': entrada_valor, 'data_prevista': data_orcamento.isoformat()},
                        {'etapa': 'Entrega do material', 'valor': valor_entrega, 'data_prevista': (data_orcamento + timedelta(days=prazo_entrega_dias)).isoformat()},
                    ],
                    "material_nome": nomes_materiais,
                    "material_id": primeiro_item['material_id'],
                    "itens": itens,
                    "quantidade": sum((item['area_m2'] + sum(c.get('area_m2', 0) for c in item.get('complementos', []))) * item.get('quantidade_pecas', 1) for item in itens),
                    "unidade": 'm²',
                    "largura": primeiro_item['comprimento'],
                    "altura": primeiro_item['largura'],
                    "observacoes": valor('observacoes', ''),
                    "valor_total": total_final,
                    "status": orcamento_existente.get('status', 'Em análise') if orcamento_existente else "Em análise",
                    "data": orcamento_existente.get('data', data_orcamento.isoformat()) if orcamento_existente else data_orcamento.isoformat()
                }
                if orcamento_existente:
                    dados_orcamento['revisao'] = int(orcamento_existente.get('revisao', 0)) + 1
                    dados_orcamento['revisado_por'] = usuario['nome']
                    dados_orcamento['revisado_em'] = datetime.now().isoformat(timespec='seconds')
                    orcamento_existente.update(dados_orcamento)
                    registrar_auditoria(usuario, 'revisou orçamento e itens', 'orçamento', numero, f"Revisão {dados_orcamento['revisao']} - {cliente['nome']} - {moeda(total_final)}")
                else:
                    banco_orcamentos.append(dados_orcamento)
                    registrar_auditoria(usuario, 'criou', 'orçamento', numero, f'{cliente["nome"]} - {moeda(total_final)}')
                rascunho_id_enviado = valor('rascunho_id').strip()
                if rascunho_id_enviado:
                    excluir_rascunho_vendedor(usuario, rascunho_id_enviado)

            if not numero_novo:
                motivos = []
                if not cliente:
                    motivos.append('Cliente não selecionado.')
                if not itens:
                    motivos.append('Há item, adicional ou acabamento com nome, material ou medida inválida.')
                if not forma_pagamento:
                    motivos.append('Forma de pagamento não selecionada.')
                if entrada_valor < 0:
                    motivos.append('Entrada negativa.')
                elif total_final > 0 and entrada_valor > total_final:
                    motivos.append(f'Entrada ({moeda(entrada_valor)}) maior que o total ({moeda(total_final)}).')
                if prazo_entrega_dias <= 0:
                    motivos.append('Prazo de entrega inválido.')
                if not (0 <= desconto_percentual <= 100):
                    motivos.append('Desconto fora do intervalo de 0% a 100%.')
                if not ((gordura_percentual == gordura_percentual) and (0 <= gordura_percentual < 1e9)):
                    motivos.append('Gordura interna inválida (não pode ser negativa).')
                mensagem_detalhada = 'O orçamento não foi salvo. Pendências: ' + (' '.join(motivos) if motivos else 'revise os campos e tente novamente.')
                self.pagina_erro(400, mensagem_detalhada)
                return
            self.send_response(303)
            self.send_header('Location', '/orcamentos' + (f'?sucesso=1&baixar={numero_novo}' if numero_novo else ''))
            self.end_headers()
            return

        self.send_response(404)
        self.end_headers()


if __name__ == '__main__':
    porta = int(os.environ.get('PORT', 5000))
    endereco = ('0.0.0.0', porta)
    servidor = ThreadingHTTPServer(endereco, MeuServidor)
    servidor.daemon_threads = True
    threading.Thread(target=manutencao, daemon=True).start()
    # Prepara o logo e o gerador de PDF em segundo plano, para o primeiro PDF não esperar.
    threading.Thread(target=lambda: (carregar_logo_pdf(), __import__('reportlab.platypus')), daemon=True).start()
    print(f"Sistema online na porta {porta}...")
    servidor.serve_forever()
