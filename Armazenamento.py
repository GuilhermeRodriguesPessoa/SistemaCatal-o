"""Grava os dados no Firestore em coleções separadas, enviando só o que mudou, e faz backups."""
import gzip
import json
import threading
from datetime import datetime

MARCADOR = ('sistema', 'estrutura_v2')
PARTE_BACKUP = 900_000       # bytes; cada documento do Firestore aceita cerca de 1 MB
MAX_BACKUPS_DIARIOS = 30


def _texto(valor):
    return json.dumps(valor, ensure_ascii=False, sort_keys=True, default=str)


def _documentos_da_lista(nome, registros):
    """Transforma uma lista em {id_do_documento: conteúdo}."""
    documentos = {}
    if nome == 'auditoria':  # um documento por dia, para gastar poucas leituras
        for registro in list(registros):
            dia = str(registro.get('data_hora', ''))[:10] or 'sem_data'
            documentos.setdefault(dia, {'entradas': []})['entradas'].append(registro)
        return documentos
    campo = 'numero' if nome == 'orcamentos' else 'id'
    for registro in list(registros):
        base = str(registro.get(campo) or 'sem_id').replace('/', '_')
        chave, repeticao = base, 1
        while chave in documentos:
            repeticao += 1
            chave = f'{base}~{repeticao}'
        documentos[chave] = {'dado': registro}
    return documentos


class Armazenamento:
    def __init__(self, db):
        self.db = db
        self.salvo = {}   # (colecao, id) -> texto do que já está na nuvem
        self.ordem = {}   # (colecao, id) -> posição na lista
        self.trava = threading.Lock()

    def _desejado(self, dados):
        desejado = {}
        for nome, valor in list(dados.items()):
            if not isinstance(valor, list):
                desejado[('config', nome)] = {'dado': valor}
                continue
            proxima = max((n for (col, _), n in self.ordem.items() if col == nome), default=0)
            for chave, conteudo in _documentos_da_lista(nome, valor).items():
                if nome != 'auditoria':
                    if (nome, chave) not in self.ordem:
                        proxima += 1
                        self.ordem[(nome, chave)] = proxima
                    conteudo['_ordem'] = self.ordem[(nome, chave)]
                desejado[(nome, chave)] = conteudo
        return desejado

    def _gravar(self, operacoes):
        """operacoes: lista de ((colecao, id), conteudo ou None para excluir)."""
        for inicio in range(0, len(operacoes), 100):
            grupo = operacoes[inicio:inicio + 100]
            lote = self.db.batch()
            textos = []
            for (colecao, chave), conteudo in grupo:
                ref = self.db.collection(colecao).document(chave)
                if conteudo is None:
                    lote.delete(ref)
                    textos.append(None)
                else:
                    textos.append(_texto(conteudo))
                    lote.set(ref, json.loads(textos[-1]))
            lote.commit(timeout=30)
            for (identificador, _), texto in zip(grupo, textos):
                if texto is None:
                    self.salvo.pop(identificador, None)
                else:
                    self.salvo[identificador] = texto

    def salvar(self, dados):
        with self.trava:
            desejado = self._desejado(dados)
            operacoes = [(k, v) for k, v in desejado.items() if self.salvo.get(k) != _texto(v)]
            operacoes += [(k, None) for k in self.salvo if k not in desejado]
            self._gravar(operacoes)

    def _ler(self, listas):
        dados, self.salvo, self.ordem = {}, {}, {}
        for documento in self.db.collection('config').stream():
            conteudo = documento.to_dict()
            dados[documento.id] = conteudo['dado']
            self.salvo[('config', documento.id)] = _texto(conteudo)
        for nome in listas:
            documentos = [(d.id, d.to_dict()) for d in self.db.collection(nome).stream()]
            for chave, conteudo in documentos:
                self.salvo[(nome, chave)] = _texto(conteudo)
            if nome == 'auditoria':
                dados[nome] = [e for _, c in sorted(documentos) for e in c['entradas']]
            else:
                documentos.sort(key=lambda par: par[1].get('_ordem', 0))
                for chave, conteudo in documentos:
                    self.ordem[(nome, chave)] = conteudo.get('_ordem', 0)
                dados[nome] = [c['dado'] for _, c in documentos]
        return dados

    def carregar(self, dados_locais, listas_padrao):
        """Lê as coleções. Na primeira vez, migra o documento antigo, sem apagá-lo."""
        marcador = self.db.collection(MARCADOR[0]).document(MARCADOR[1]).get()
        if marcador.exists:
            return self._ler(marcador.to_dict()['listas'])

        antigo = self.db.collection('sistema').document('dados_gerais').get()
        origem = antigo.to_dict() if antigo.exists else dados_locais()
        for nome in listas_padrao:
            origem.setdefault(nome, [])
        listas = [n for n, v in origem.items() if isinstance(v, list)]
        # Cópia restaurável, feita antes de qualquer mudança. Se falhar, a migração não começa.
        self.backup(origem, datetime.now().strftime('%Y%m%d_%H%M%S') + '_pre_migracao')
        print('📦 Migrando os dados para coleções separadas...', flush=True)
        self._ler(listas)     # registra restos de uma tentativa anterior, que serão removidos
        self.ordem = {}
        self.salvar(origem)
        novo = self._ler(listas)

        for nome, valor in origem.items():
            lido = novo.get(nome)
            if nome == 'auditoria':
                igual = sorted(map(_texto, valor)) == sorted(map(_texto, lido))
            else:
                igual = _texto(valor) == _texto(lido)
            if not igual:
                raise RuntimeError(f'Migração não conferiu em "{nome}". Nada foi apagado.')
        self.db.collection(MARCADOR[0]).document(MARCADOR[1]).set(
            {'listas': listas, 'migrado_em': datetime.now().isoformat(timespec='seconds')})
        print('✅ Migração conferida.', flush=True)
        return novo

    # --- Backups ---
    def existe_backup(self, identificador):
        return self.db.collection('backups').document(identificador).get().exists

    def backup(self, dados, identificador):
        conteudo = gzip.compress(_texto(dados).encode('utf-8'))
        partes = [conteudo[i:i + PARTE_BACKUP] for i in range(0, len(conteudo), PARTE_BACKUP)]
        for numero, parte in enumerate(partes):
            self.db.collection('backups_partes').document(f'{identificador}_{numero}').set({'dados': parte})
        # O cabeçalho é gravado por último: só existe se todas as partes foram salvas.
        self.db.collection('backups').document(identificador).set(
            {'partes': len(partes), 'criado_em': datetime.now().isoformat(timespec='seconds')})

    def ler_backup(self, identificador):
        cabecalho = self.db.collection('backups').document(identificador).get().to_dict()
        if 'partes' not in cabecalho:    # backup antigo, gravado em um único documento
            return cabecalho
        total = cabecalho['partes']
        conteudo = b''.join(
            self.db.collection('backups_partes').document(f'{identificador}_{n}').get().to_dict()['dados']
            for n in range(total))
        return json.loads(gzip.decompress(conteudo))

    def listar_backups(self):
        """Identificadores, do mais novo para o mais antigo."""
        ids = [d.id for d in self.db.collection('backups').stream()]
        return sorted(ids, key=lambda i: i.replace('-', ''), reverse=True)

    def redefinir_ordem(self):
        """Faz o próximo salvamento seguir a ordem atual das listas."""
        with self.trava:
            self.ordem = {}

    def limpar_backups_antigos(self):
        diarios = sorted((d for d in self.db.collection('backups').stream() if len(d.id) == 10), key=lambda d: d.id)
        for documento in diarios[:-MAX_BACKUPS_DIARIOS]:
            for n in range(documento.to_dict()['partes']):
                self.db.collection('backups_partes').document(f'{documento.id}_{n}').delete()
            self.db.collection('backups').document(documento.id).delete()
