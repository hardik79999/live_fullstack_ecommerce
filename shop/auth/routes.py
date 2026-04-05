import uuid
from datetime import datetime, timedelta

from flask import Blueprint, current_app, request, session
from flask_jwt_extended import create_access_token, jwt_required

from shop.extensions import bcrypt, db
from shop.models import OTPAction, Otp, Role, User
from shop.utils.api_response import error_response, success_response
from shop.utils.email_service import send_password_reset_otp_email, send_verification_email, verify_token

auth_bp = Blueprint('auth', __name__)

PASSWORD_RESET_SESSION_KEY = 'password_reset_flow'
PASSWORD_RESET_OTP_EXPIRY_MINUTES = 5
PASSWORD_RESET_MAX_ATTEMPTS = 5


def _validate_password_strength(password):
    password = str(password or '')
    if len(password) < 8:
        return 'Password must be at least 8 characters long.'
    if not any(char.isupper() for char in password):
        return 'Password must include at least one uppercase letter.'
    if not any(char.islower() for char in password):
        return 'Password must include at least one lowercase letter.'
    if not any(char.isdigit() for char in password):
        return 'Password must include at least one number.'
    return None


def _clear_password_reset_flow():
    session.pop(PASSWORD_RESET_SESSION_KEY, None)
    session.modified = True


def _store_password_reset_flow(user):
    flow = {
        'request_id': uuid.uuid4().hex,
        'user_id': user.id,
        'email': user.email,
        'verified': False,
        'attempts': 0,
        'expires_at': (datetime.utcnow() + timedelta(minutes=PASSWORD_RESET_OTP_EXPIRY_MINUTES)).isoformat(),
    }
    session[PASSWORD_RESET_SESSION_KEY] = flow
    session.modified = True
    return flow


def _get_password_reset_flow(request_id=None):
    flow = session.get(PASSWORD_RESET_SESSION_KEY)
    if not flow:
        return None

    if request_id and flow.get('request_id') != request_id:
        return None

    expires_at_raw = flow.get('expires_at')
    if not expires_at_raw:
        _clear_password_reset_flow()
        return None

    try:
        expires_at = datetime.fromisoformat(expires_at_raw)
    except ValueError:
        _clear_password_reset_flow()
        return None

    if expires_at < datetime.utcnow():
        _clear_password_reset_flow()
        return None

    return flow


def _invalidate_unused_password_reset_otps(user_id, actor_id):
    Otp.query.filter_by(
        user_id=user_id,
        order_id=None,
        action=OTPAction.password_reset,
        is_used=False,
        is_active=True,
    ).update({
        'is_used': True,
        'updated_by': actor_id,
    }, synchronize_session=False)


def _generate_password_reset_otp(user):
    otp_code = f"{uuid.uuid4().int % 1000000:06d}"
    otp_entry = Otp(
        user_id=user.id,
        order_id=None,
        otp_code=otp_code,
        action=OTPAction.password_reset,
        is_used=False,
        expires_at=datetime.utcnow() + timedelta(minutes=PASSWORD_RESET_OTP_EXPIRY_MINUTES),
        created_by=user.id,
        updated_by=user.id,
        is_active=True,
    )
    db.session.add(otp_entry)
    return otp_entry, otp_code


@auth_bp.route('/signup', methods=['POST'])
def signup():
    data = request.get_json() or {}
    username = (data.get('username') or '').strip()
    email = (data.get('email') or '').strip()
    password = data.get('password')
    phone = (data.get('phone') or '').strip() or None
    requested_role = (data.get('role') or 'customer').lower().strip()

    if not username or not email or not password:
        return error_response('Username, email, and password are required!', status_code=400)

    if requested_role not in {'customer', 'seller'}:
        return error_response("Invalid role. Must be 'customer' or 'seller'.", status_code=400)

    existing_user = User.query.filter((User.email == email) | (User.username == username)).first()
    if existing_user:
        return error_response('User with this email or username already exists!', status_code=409)

    user_role = Role.query.filter_by(role_name=requested_role).first()
    if not user_role:
        return error_response('System roles not initialized', status_code=500)

    hashed_password = bcrypt.generate_password_hash(password).decode('utf-8')
    new_user = User(
        username=username,
        email=email,
        password=hashed_password,
        phone=phone,
        role_id=user_role.id,
        is_active=True,
        is_verified=False,
    )
    db.session.add(new_user)
    db.session.commit()

    email_sent = send_verification_email(new_user.email)
    if requested_role == 'seller':
        current_app.logger.info('New seller registered: %s (%s)', username, email)

    email_status = 'Verification email sent!' if email_sent else 'Account created, but verification email could not be sent.'
    response_message = (
        f"{requested_role.capitalize()} registered successfully! Please check your email to verify."
        if email_sent
        else f"{requested_role.capitalize()} registered successfully, but the verification email could not be sent right now."
    )

    return success_response(
        response_message,
        status_code=201,
        notification_status='success' if email_sent else 'warning',
        email_delivery='sent' if email_sent else 'failed',
        email_status=email_status,
    )


@auth_bp.route('/login', methods=['POST'])
def login():
    data = request.get_json() or {}
    email = (data.get('email') or '').strip()
    password = data.get('password')

    if not email or not password:
        return error_response('Email and password are required', status_code=400)

    user = User.query.filter_by(email=email).first()
    if not user or not bcrypt.check_password_hash(user.password, password):
        return error_response('Invalid email or password', status_code=401)

    if not user.is_active:
        return error_response('Your account has been deactivated. Contact support.', status_code=403)

    if not user.is_verified:
        return error_response('Account not verified. Please check your email for the verification link.', status_code=403)

    access_token = create_access_token(
        identity=str(user.uuid),
        additional_claims={'role': user.role.role_name},
        expires_delta=timedelta(days=1),
    )

    return success_response(
        'Login successful!',
        access_token=access_token,
        user={
            'uuid': user.uuid,
            'username': user.username,
            'email': user.email,
            'role': user.role.role_name,
        },
    )


@auth_bp.route('/verify-email/<token>', methods=['GET'])
def verify_email(token):
    email = verify_token(token)
    if not email:
        return error_response('The verification link is invalid or has expired.', status_code=400)

    user = User.query.filter_by(email=email).first()
    if not user:
        return error_response('User not found.', status_code=404)

    if user.is_verified:
        return success_response('Account is already verified. You can login now.')

    user.is_verified = True
    db.session.commit()
    return success_response('Email verified successfully! Your account is now active and you can login.')


@auth_bp.route('/logout', methods=['POST'])
@jwt_required(optional=True)
def logout():
    _clear_password_reset_flow()
    return success_response('Logout acknowledged. Clear the token on the client to complete sign out.')


@auth_bp.route('/forgot-password/request', methods=['POST'])
def request_forgot_password_otp():
    data = request.get_json() or {}
    email = (data.get('email') or '').strip().lower()

    if not email:
        return error_response('Email is required.', status_code=400)

    user = User.query.filter_by(email=email).first()
    if not user:
        return error_response('No account found with that email address.', status_code=404)

    if not user.is_active:
        return error_response('Your account has been deactivated. Contact support.', status_code=403)

    try:
        _invalidate_unused_password_reset_otps(user.id, user.id)
        _, otp_code = _generate_password_reset_otp(user)
        flow = _store_password_reset_flow(user)
        db.session.commit()
    except Exception:
        db.session.rollback()
        current_app.logger.exception('Failed to generate forgot-password OTP for %s', email)
        _clear_password_reset_flow()
        return error_response('Unable to start password reset right now. Please try again.', status_code=500)

    email_sent = send_password_reset_otp_email(
        customer_email=user.email,
        customer_name=user.username or 'Customer',
        otp_code=otp_code,
        expires_in_minutes=PASSWORD_RESET_OTP_EXPIRY_MINUTES,
    )

    return success_response(
        'OTP sent to your registered email.' if email_sent else 'OTP generated, but the email could not be delivered. Please try again.',
        reset_token=flow['request_id'],
        expires_in_minutes=PASSWORD_RESET_OTP_EXPIRY_MINUTES,
        email_status='sent' if email_sent else 'failed',
    )


@auth_bp.route('/forgot-password/verify-otp', methods=['POST'])
def verify_forgot_password_otp():
    data = request.get_json() or {}
    request_id = (data.get('reset_token') or '').strip()
    otp_code = (data.get('otp_code') or '').strip()

    if not request_id or not otp_code:
        return error_response('reset_token and otp_code are required.', status_code=400)

    if not otp_code.isdigit() or len(otp_code) != 6:
        return error_response('OTP must be a 6-digit code.', status_code=400)

    flow = _get_password_reset_flow(request_id)
    if not flow:
        return error_response('Password reset session expired. Please request a new OTP.', status_code=400)

    if int(flow.get('attempts', 0)) >= PASSWORD_RESET_MAX_ATTEMPTS:
        _clear_password_reset_flow()
        return error_response('Maximum OTP attempts reached. Please request a new OTP.', status_code=429)

    user = User.query.filter_by(id=flow.get('user_id'), is_active=True).first()
    if not user:
        _clear_password_reset_flow()
        return error_response('User not found for this password reset request.', status_code=404)

    otp_entry = Otp.query.filter_by(
        user_id=user.id,
        order_id=None,
        action=OTPAction.password_reset,
        otp_code=otp_code,
        is_used=False,
        is_active=True,
    ).order_by(Otp.created_at.desc()).first()

    if not otp_entry or (otp_entry.expires_at and otp_entry.expires_at < datetime.utcnow()):
        flow['attempts'] = int(flow.get('attempts', 0)) + 1
        session[PASSWORD_RESET_SESSION_KEY] = flow
        session.modified = True

        if flow['attempts'] >= PASSWORD_RESET_MAX_ATTEMPTS:
            try:
                _invalidate_unused_password_reset_otps(user.id, user.id)
                db.session.commit()
            except Exception:
                db.session.rollback()
            _clear_password_reset_flow()
            return error_response('Too many incorrect OTP attempts. Please request a new OTP.', status_code=429, attempts_remaining=0)

        return error_response(
            'Invalid or expired OTP. Please try again.',
            status_code=400,
            attempts_remaining=PASSWORD_RESET_MAX_ATTEMPTS - flow['attempts'],
        )

    try:
        otp_entry.is_used = True
        otp_entry.updated_by = user.id
        _invalidate_unused_password_reset_otps(user.id, user.id)
        db.session.commit()
    except Exception:
        db.session.rollback()
        current_app.logger.exception('Failed to verify forgot-password OTP for %s', user.email)
        return error_response('Unable to verify OTP right now. Please try again.', status_code=500)

    flow['verified'] = True
    flow['attempts'] = 0
    session[PASSWORD_RESET_SESSION_KEY] = flow
    session.modified = True

    return success_response(
        'OTP verified successfully.',
        reset_token=flow['request_id'],
        can_reset_password=True,
    )


@auth_bp.route('/forgot-password/reset', methods=['POST'])
def reset_forgotten_password():
    data = request.get_json() or {}
    request_id = (data.get('reset_token') or '').strip()
    password = data.get('password')
    confirm_password = data.get('confirm_password')

    if not request_id or not password or not confirm_password:
        return error_response('reset_token, password, and confirm_password are required.', status_code=400)

    if password != confirm_password:
        return error_response('Passwords do not match.', status_code=400)

    password_error = _validate_password_strength(password)
    if password_error:
        return error_response(password_error, status_code=400)

    flow = _get_password_reset_flow(request_id)
    if not flow:
        return error_response('Password reset session expired. Please request a new OTP.', status_code=400)

    if not flow.get('verified'):
        return error_response('Verify the OTP before resetting your password.', status_code=403)

    user = User.query.filter_by(id=flow.get('user_id'), is_active=True).first()
    if not user:
        _clear_password_reset_flow()
        return error_response('User not found for this password reset request.', status_code=404)

    try:
        user.password = bcrypt.generate_password_hash(password).decode('utf-8')
        user.updated_by = user.id
        _invalidate_unused_password_reset_otps(user.id, user.id)
        db.session.commit()
    except Exception:
        db.session.rollback()
        current_app.logger.exception('Failed to reset password for %s', user.email)
        return error_response('Unable to update password right now. Please try again.', status_code=500)

    _clear_password_reset_flow()
    return success_response('Password updated successfully. You can login now.')
