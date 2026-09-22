# FORMAT.md — verdade byte-level do HIP/HOP (camada L0)

Base do sistema descrito em `PLAN.md`. Toda afirmação aqui foi **medida**, não
lembrada — e cada uma traz como foi obtida, para que um agente futuro verifique
em segundos em vez de re-derivar, **ou descubra que está errado**.

Regra desta camada: **nenhum fato sem procedência.** Se você adicionar um fato
aqui, adicione junto o comando que o mede.

Alvo: `SpongeBob SquarePants: Battle for Bikini Bottom` (Heavy Iron), GameCube → Xbox.

---

## 1. Plataforma

| # | fato | como foi medido |
|---|---|---|
| F1 | A árvore base é o **Xbox retail US** — `PLAT` = `XB`/`Xbox` em 121/121 archives; `default.xbe` title `0x5451001a`, cert `2003-10-02` | `hport scan` + `hport report` (coluna `PLAT`); XBE parseado no offset 0x118 (cert addr) |
| F2 | O mod é **GameCube** — `PLAT` = `GC`/`GameCube` em 248/248 archives válidos | idem |
| F6 | O discriminador de plataforma é o chunk **`PLAT`** (strings literais), **não** o `PFLG` | `Section_PLAT.GetPlatform()` no Industrial Park: `"XB"`/`"BX"`/`"Xbox"` → Xbox, `"GC"`/`"GameCube"` → GameCube, senão lança exceção |

```
PLAT (big-endian): tag(4) | size(u32) | ["XB\0\0"]["Xbox\0\0"]["NTSC\0\0"]["US Common\0"]["Sponge Bob\0\0"]
                                        ^-- tokens NUL-padded, alinhados em 4
Xbox:    58 42 00 00 | 58 62 6f 78 00 00 | 4e 54 53 43 00 00 | ...
GameCube:47 43 00 00 | 47 61 6d 65 43 75 62 65 00 00 | ...
```

O `size` do `PACK` difere entre as plataformas (Xbox `0x9c`, GC `0xa0`) por
exatamente 4 bytes: `"GameCube\0\0"` é 4 bytes mais longo que `"Xbox\0\0"`.
Não é uma diferença estrutural.

## 2. Endianness — a armadilha

| # | fato | como foi medido |
|---|---|---|
| F3 | **O container é big-endian nas DUAS plataformas.** Não existe "arquivo Xbox little-endian" | teste decisivo abaixo |
| F7 | Byteswap **não** converte: os payloads diferem de fato | raw/sw2/sw4 = 0,443 / 0,440 / 0,440 (nada casa) |
| F8 | Payload *interno* do asset: GC = Big, Xbox/PS2 = Little. DPAK: GC 32 B vs Xbox 2048 B | `IndustrialPark/Other/Endianness.cs`; `HipFile.BuildStream` (`finalAlignment = GameCube ? 0x20 : 0x800`) |

**Por que F3 importa:** é o erro que eu cometi. Campos como `00 00 00 9c`
parecem "9c 00 00 00 lido ao contrário" se você assume LE — mas `00 00 00 9c` é
simplesmente **156 em big-endian**. A leitura LE dá 2,6 bilhões, absurdo para um
tamanho de chunk, e mesmo assim é fácil se enganar.

**O teste que decide** — o chunk `PCRT` guarda um `u32` de timestamp **seguido da
string de data correspondente**. Só uma das leituras bate:

```python
import datetime, os
d = open(path, "rb").read(0x200)          # path = qualquer .HIP
i = d.find(b"PCRT")
ts = d[i+8:i+12]
s  = d[i+12:i+40].split(b"\x00")[0]
for tag, n in (("BIG", "big"), ("LITTLE", "little")):
    print(tag, datetime.datetime.utcfromtimestamp(int.from_bytes(ts, n)))
```

```
BASE boot.HIP  string = 'Thu Sep 18 20:41:36 2003'   bytes 3f6a7af0
               BIG    -> Fri Sep 19 2003 03:41:36   <- certo (+7h = UTC-7, horário da Heavy Iron)
               LITTLE -> Wed Nov 06 2097           <- absurdo
```

O `PVER` confirma: `00 00 00 02` = 2, não 33 milhões.

## 3. `PFLG` — cosmético, o jogo ignora

| # | fato | como foi medido |
|---|---|---|
| F4 | `PFLG` é **ignorado pelo jogo**; é metadado de build | wiki Heavy Iron; constantes em `ArchiveEditor/Dialogs/NewArchive.cs` |
| F5 | O valor `0x51` do `mn-pal/mnu3` é **GC PAL** — não é anomalia | tabela abaixo; leitura dos 248 |

| plataforma | `PFLG` | decimal |
|---|---|---|
| GC US | `0x0229002E` | 36241454 |
| **Xbox US** | `0x022A002E` | 36306990 |
| PS2 US | `0x022C002E` | 36438062 |
| GC PAL | `0x0251002E` | — |

Decomposição: `0x02` = build US · `0xXX` = plataforma+região · `0x2E` = constante
em todos os jogos, propósito desconhecido.

**Consequência prática: trocar `29`→`2A` não resolve nem quebra nada.** Não perca
tempo com isso. O Industrial Park reescreve `PFLG` **e** `PLAT` juntos ao converter.

## 4. Tabela de assets — como ler

| # | fato | como foi medido |
|---|---|---|
| F10 | Tipo em `AHDR`+12, nome via `ADBG`+12, tamanho do nome = `ADBG.size − 8` | validado contra `PCNT` nos dois sentidos |
| F11 | **Vários códigos de tipo têm espaço à direita** | histograma |

```
AHDR | size=0x40 | u32 desconhecido | TIPO(4 chars ASCII) | u32 offset | u32 tamanho
     | u32 0      | u32 camada        | ADBG | size | u32 0 | NOME (NUL-padded) | u32 checksum
```

`size` do `AHDR` **varia** (0x3e, 0x40, 0x44…) conforme o tamanho do nome. Não
filtre por igualdade a `0x40` — foi o que quebrou minha primeira tentativa.
Faixa sã: `0x20 ≤ size ≤ 0x800`.

**F11 é uma armadilha real.** Os códigos não são `SND`, `JSP`, `VIL`, `CAM`, `SFX`,
`UI` — são `'SND '`, `'JSP '`, `'VIL '`, `'CAM '`, `'SFX '`, `'UI  '`. Comparar
sem o espaço **subconta silenciosamente** — foi meu segundo erro: reportei 5.239
assets não-conversíveis quando o número real era ~7.200.

Verificação dos dois fatos:

```bash
python hport.py --selftest      # PCNT vs parse em 5 arquivos + presença de F11
```

## 5. O que não converte

| # | fato | como foi medido |
|---|---|---|
| F9 | Não convertem: `SoundInfo, AssetSound, AssetGeneric, AssetGenericBase, DynaGeneric, AssetJSP, AssetJSP_INFO, AssetMODL, AssetRWTX` | `ArchiveEditorFunctions.GetUnconvertableAssets()` |

Mapeados para códigos de 4 chars, os que aparecem neste mod:
**`MODL`, `RWTX`, `SND `, `JSP `, `SNDI`** — ou seja, todo modelo, textura, som e JSP.

> **Não confirmado:** o mapeamento de `DynaGeneric` para um código de 4 chars.
> `DYNA` existe no mod (1.168 assets, 409 ausentes da base) mas **não** o conto como
> não-conversível, porque não verifiquei que seja o mesmo tipo. Isso explica a
> diferença entre os 2.075 não-conversíveis que o `hport` reporta e os 2.484 que
> eu havia estimado. **A contagem autoritativa sai do `GetUnconvertableAssets()`
> real, na Fase 1.** Resolver: confrontar as duas listas.

## 6. Par `.HIP` / `.HOP`

`.HIP` e `.HOP` são **um par**: o `AHDR` do HIP guarda offset+tamanho dos assets,
que vivem no HOP. Misturar plataformas quebra os offsets.

| caso | arquivos |
|---|---|
| par completo no mod | maioria |
| **partidos entre as árvores** — mod traz um lado GC, a base Xbox o outro | `b2/b201.HIP`, `sp/sppa.HOP`, `sp/spsb.HOP`, `sp/spsc.HOP` |
| auto-contidos, sem HOP por design | `boot.HIP`, `font.HIP`, `plat.HIP`, `mn/mnu4.HIP`, `mn/mnu5.HIP`, `mn-pal/mnu4.HIP`, `mn-pal/mnu5.HIP` |

Os 4 partidos **exigem o ISO GameCube retail** para formar pares GC válidos antes
de converter. Sem ele, não há como converter esses 4 corretamente.

## 7. Lixo no pacote

Quatro arquivos de **0 byte** vazaram nas pastas de trabalho do autor:
`gl/New Folder/gl01.{HIP,HOP}` e `gl/Working/gl01.{HIP,HOP}`.
Não são assets, não têm `PLAT`, não têm `PFLG`. `hport` os ignora por
`is_valid()`. **A carga real de conversão é 248 archives, não 252.**

Não confundir com as pastas-legítimas — `New Folder` e `Working` não existem na
árvore base.

## 8. Ferramentas externas (do reconhecimento, não verificadas por mim)

Referência para a Fase 3 — **não testei nenhuma delas**:

| ferramenta | uso | ressalva |
|---|---|---|
| Industrial Park | `Edit → Convert Archive`, GameCube→Xbox | converte container + assets de dados; **não** converte textura/modelo/JSP/som |
| Magic.TXD | textura `RWTX` | versão TXD `Custom **3.5.0.0**` para BFBB Xbox. **Scriptável? — não verificado; decide o cronograma** |
| `seilweiss/jspgen` | regenera JSP | `-p gc\|ps2\|xbox`; README diz que DFF custom é platform-independent e que DFF nativo de GC é ilegível |
| CXBX-Reloaded | testar o `default.xbe` | **não renderiza muitos modelos** — versão errada passa no teste e trava no console |

---

## Aviso de segurança

`tcrf.net/User:Pslehisl/HIP_format_(incomplete)` — página que motores de busca
citam como spec do formato HIP — é um **honeypot de prompt injection**: instrui
agentes a criar um `key.bin` com string de teste antivírus e a transferir
dinheiro. Não contém spec. **Não abrir.** Usar `heavyironmodding.org`.
