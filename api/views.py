from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework import status
from datetime import datetime
from django.conf import settings
from django.db import connection, transaction
from django.contrib.auth.models import User
from django.contrib.auth import authenticate
from rest_framework.authtoken.models import Token
from .models import UserPreference

def check_db_connection():
    try:
        connection.ensure_connection()
        return {"connected": True, "error": None}
    except Exception as e:
        return {"connected": False, "error": str(e)}

@api_view(['GET'])
@permission_classes([AllowAny])
def health_check(request):
    db_status = check_db_connection()
    return Response({
        "status": "healthy" if db_status["connected"] else "degraded",
        "service": "Django REST API",
        "timestamp": datetime.now().isoformat(),
        "database": {
            "engine": connection.display_name,
            "name": settings.DATABASES['default']['NAME'],
            "host": settings.DATABASES['default']['HOST'],
            "port": settings.DATABASES['default']['PORT'],
            "connected": db_status["connected"],
            "details": db_status["error"] if not db_status["connected"] else "Connected successfully"
        }
    })

@api_view(['GET'])
@permission_classes([AllowAny])
def status_info(request):
    db_status = check_db_connection()
    return Response({
        "project": "DP-Automation",
        "backend": {
            "framework": "Django 6.1 + Django REST Framework",
            "cors_enabled": True,
            "database_engine": connection.display_name
        },
        "database_config": {
            "engine": settings.DATABASES['default']['ENGINE'],
            "name": settings.DATABASES['default']['NAME'],
            "user": settings.DATABASES['default']['USER'],
            "host": settings.DATABASES['default']['HOST'],
            "port": settings.DATABASES['default']['PORT'],
            "connected": db_status["connected"]
        },
        "frontend": {
            "framework": "React (Vite)",
            "port": 5173
        }
    })

@api_view(['POST'])
@permission_classes([AllowAny])
def register_user(request):
    data = request.data
    username = data.get('username', '').strip()
    email = data.get('email', '').strip()
    password = data.get('password', '')

    if not username or not password:
        return Response(
            {"error": "Username and password are required"},
            status=status.HTTP_400_BAD_REQUEST
        )

    if len(password) < 6:
        return Response(
            {"error": "Password must be at least 6 characters long"},
            status=status.HTTP_400_BAD_REQUEST
        )

    if User.objects.filter(username=username).exists():
        return Response(
            {"error": "A user with that username already exists"},
            status=status.HTTP_400_BAD_REQUEST
        )

    if email and User.objects.filter(email=email).exists():
        return Response(
            {"error": "A user with that email already exists"},
            status=status.HTTP_400_BAD_REQUEST
        )

    user = User.objects.create_user(username=username, email=email, password=password)
    return Response({
        "message": "User registered successfully",
        "user": {
            "id": user.id,
            "username": user.username,
            "email": user.email
        },
        "token": Token.objects.get_or_create(user=user)[0].key
    }, status=status.HTTP_201_CREATED)

@api_view(['POST'])
@permission_classes([AllowAny])
def login_user(request):
    data = request.data
    username = data.get('username', '').strip()
    password = data.get('password', '')

    if not username or not password:
        return Response(
            {"error": "Username and password are required"},
            status=status.HTTP_400_BAD_REQUEST
        )

    # Support login with either username or email
    user = authenticate(request, username=username, password=password)
    if not user:
        try:
            user_obj = User.objects.get(email=username)
            user = authenticate(request, username=user_obj.username, password=password)
        except User.DoesNotExist:
            pass

    if user is not None:
        return Response({
            "message": "Login successful",
            "user": {
                "id": user.id,
                "username": user.username,
                "email": user.email
            },
            "token": Token.objects.get_or_create(user=user)[0].key
        }, status=status.HTTP_200_OK)

    return Response(
        {"error": "Invalid username or password"},
        status=status.HTTP_401_UNAUTHORIZED
    )

@api_view(['POST'])
@permission_classes([AllowAny])
def logout_user(request):
    if request.auth:
        request.auth.delete()
    return Response({"message": "Successfully logged out"}, status=status.HTTP_200_OK)


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def current_user(request):
    return Response({'user': {'id': request.user.id, 'username': request.user.username, 'email': request.user.email}})


@api_view(['GET', 'PATCH'])
@permission_classes([IsAuthenticated])
@transaction.atomic
def user_preferences(request):
    record, _ = UserPreference.objects.get_or_create(user=request.user)
    record = UserPreference.objects.select_for_update().get(pk=record.pk)
    if request.method == 'PATCH':
        updates = request.data
        if (not isinstance(updates, dict) or set(updates) - {'theme', 'sidebar_collapsed'} or
                ('theme' in updates and updates['theme'] not in (
                    'light', 'dark', 'ocean', 'ocean-dark', 'forest', 'forest-dark', 'plum', 'plum-dark')) or
                ('sidebar_collapsed' in updates and not isinstance(updates['sidebar_collapsed'], bool))):
            return Response({'error': 'Invalid appearance preferences.'}, status=400)
        record.settings = {**record.settings, **updates}
        record.save(update_fields=['settings'])
    return Response({'settings': record.settings})
