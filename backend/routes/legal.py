"""Public legal pages for the Alvenook app.

Spanish is the primary text. An English version follows on the same page.
These routes are HTML, not the JSON API envelope.
"""

from __future__ import annotations

from fastapi import APIRouter
from fastapi.responses import HTMLResponse

router = APIRouter(tags=["Legal"])

CONTACT = "ofertix.app.help@gmail.com"

_PAGE = """<!DOCTYPE html>
<html lang="es">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{title} · Alvenook</title>
  <style>
    body {{ margin: 0; font-family: Georgia, "Iowan Old Style", serif; color: #1c1917; background: #faf7f2; }}
    main {{ max-width: 42rem; margin: 0 auto; padding: 2rem 1.25rem 3rem; line-height: 1.55; }}
    h1 {{ font-size: 1.8rem; line-height: 1.2; margin-bottom: 0.25rem; }}
    h2 {{ font-size: 1.15rem; margin-top: 1.75rem; }}
    a {{ color: #9a3412; }}
    .lang {{ margin-top: 2.5rem; padding-top: 1.5rem; border-top: 1px solid #e7e0d6; }}
    footer {{ margin-top: 2rem; font-size: 0.95rem; }}
  </style>
</head>
<body>
  <main>
    {body}
    <footer><a href="/privacy">Privacidad</a> · <a href="/terms">Términos</a> · <a href="/delete-account">Eliminar cuenta</a></footer>
  </main>
</body>
</html>
"""


def _page(title: str, body: str) -> HTMLResponse:
    return HTMLResponse(_PAGE.format(title=title, body=body))


@router.get("/privacy", response_class=HTMLResponse)
async def privacy() -> HTMLResponse:
    return _page(
        "Política de privacidad",
        f"""
    <h1>Política de privacidad</h1>
    <p>Alvenook es una aplicación de ofertas y comparación de precios. Muestra productos de tiendas y enlaces de afiliado, entre ellos impact.com, Amazon y otras redes. Si abres un enlace, la tienda puede saber que llegaste desde Alvenook y Alvenook puede recibir una comisión. El precio que pagas es el de la tienda.</p>
    <h2>Qué datos se recogen</h2>
    <ul>
      <li>El correo de la cuenta, a través de Firebase Authentication.</li>
      <li>Favoritos y alertas de precio que guardas en la app.</li>
      <li>El token de notificaciones del dispositivo, para avisarte de alertas.</li>
    </ul>
    <p>Esos datos de cuenta se guardan en Firestore. No pedimos tu dirección postal ni tu nombre en estas páginas.</p>
    <h2>Para qué se usan</h2>
    <p>Para iniciar sesión, mostrar tus favoritos, enviarte las alertas que activaste y mantener la cuenta. No vendemos estos datos.</p>
    <h2>Eliminar la cuenta</h2>
    <p>En la app, usa <strong>Eliminar cuenta</strong> (Delete account). También puedes escribir a <a href="mailto:{CONTACT}">{CONTACT}</a> desde el correo de la cuenta y pedir que la eliminemos. Las instrucciones están en <a href="/delete-account">/delete-account</a>.</p>
    <h2>Contacto</h2>
    <p><a href="mailto:{CONTACT}">{CONTACT}</a></p>
    <section class="lang" lang="en">
      <h2>Privacy policy</h2>
      <p>Alvenook is a deals and price-comparison app. It shows products from stores and affiliate links, including impact.com, Amazon, and other networks. If you open a link, the store may know you came from Alvenook, and Alvenook may earn a commission. You pay the store's price.</p>
      <p>We collect the account email through Firebase Authentication, the favourites and price alerts you save, and the device push token used for those alerts. Account data is stored in Firestore. We do not ask for a postal address or a personal name on these pages, and we do not sell this data.</p>
      <p>To delete the account, use <strong>Delete account</strong> in the app, or email <a href="mailto:{CONTACT}">{CONTACT}</a> from the account email. See <a href="/delete-account">/delete-account</a>.</p>
    </section>
        """,
    )


@router.get("/terms", response_class=HTMLResponse)
async def terms() -> HTMLResponse:
    return _page(
        "Términos de uso",
        f"""
    <h1>Términos de uso</h1>
    <p>Alvenook muestra ofertas y compara precios. Los precios, el stock y las condiciones los fija cada tienda y pueden cambiar después de que los veas en la app. Comprueba el precio final en la tienda antes de comprar.</p>
    <h2>Enlaces de afiliado</h2>
    <p>Algunos enlaces son de afiliado (impact.com, Amazon y otros). Alvenook puede recibir una comisión si compras a través de ellos. Eso no aumenta el precio que te cobra la tienda.</p>
    <h2>Cuenta</h2>
    <p>El inicio de sesión usa Firebase Authentication. Favoritos, alertas y el token de notificaciones del dispositivo se guardan para tu cuenta en Firestore. Eres responsable de la actividad de tu cuenta.</p>
    <h2>Uso aceptable</h2>
    <p>No uses Alvenook para publicar ofertas falsas, suplantar a otra persona ni interferir con el servicio.</p>
    <h2>Contacto</h2>
    <p><a href="mailto:{CONTACT}">{CONTACT}</a></p>
    <section class="lang" lang="en">
      <h2>Terms of use</h2>
      <p>Alvenook shows deals and compares prices. Stores set the price, stock, and conditions, and those can change after you see them in the app. Check the final price in the store before you buy.</p>
      <p>Some links are affiliate links (impact.com, Amazon, and others). Alvenook may earn a commission if you buy through them. That does not raise the price the store charges you.</p>
      <p>Sign-in uses Firebase Authentication. Favourites, alerts, and the device push token are stored for your account in Firestore. You are responsible for activity on your account. Do not post fake deals, impersonate someone, or interfere with the service.</p>
      <p>Contact: <a href="mailto:{CONTACT}">{CONTACT}</a></p>
    </section>
        """,
    )


@router.get("/delete-account", response_class=HTMLResponse)
async def delete_account() -> HTMLResponse:
    return _page(
        "Eliminar cuenta",
        f"""
    <h1>Eliminar cuenta</h1>
    <p>Puedes borrar tu cuenta de Alvenook y los datos asociados de estas dos formas:</p>
    <ol>
      <li>En la app, abre tu cuenta y elige <strong>Eliminar cuenta</strong> (Delete account). Eso borra los datos de la cuenta que guardamos: el perfil, los favoritos, las alertas de precio y el token de notificaciones del dispositivo vinculado a la cuenta.</li>
      <li>O escribe a <a href="mailto:{CONTACT}">{CONTACT}</a> desde el correo de la cuenta y pide la eliminación. Indica el correo con el que inicias sesión para que podamos localizar la cuenta.</li>
    </ol>
    <p>La eliminación afecta a tu cuenta de Alvenook. No cancela pedidos que ya hayas hecho en una tienda.</p>
    <section class="lang" lang="en">
      <h2>Delete account</h2>
      <p>You can delete your Alvenook account and the data stored for it in either of these ways:</p>
      <ol>
        <li>In the app, open your account and choose <strong>Delete account</strong> (Eliminar cuenta). This removes the account data we store: the profile, favourites, price alerts, and the device push token linked to the account.</li>
        <li>Or email <a href="mailto:{CONTACT}">{CONTACT}</a> from the account email and ask us to delete it. Include the email you use to sign in so we can find the account.</li>
      </ol>
      <p>Deletion applies to your Alvenook account. It does not cancel an order you already placed with a store.</p>
    </section>
        """,
    )
